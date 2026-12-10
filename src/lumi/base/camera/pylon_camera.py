from pypylon import pylon
from pypylon import genicam
import threading
import queue
import collections
import logging
import re
import time
import uuid
import datetime
from dataclasses import dataclass
from typing import Union, Tuple, Optional
import numpy as np

from .generic_camera import GenericCamera, GenericCameraConfig

def get_camera(index=0, device=None):
    tl_factory = pylon.TlFactory.GetInstance()
    if index is not None and device is None:
        if index == 0:
            device = tl_factory.CreateFirstDevice()
        else:
            for i, d in enumerate( tl_factory.EnumerateDevices() ):
                if i == index: 
                    device = d
                    break

    assert device is not None         
    camera = pylon.InstantCamera( tl_factory.CreateDevice( device ) )
    return camera

def list_devices(verbose=True):
    # Create an instant camera object with the camera device found first.
    tl_factory = pylon.TlFactory.GetInstance()
    devices = []
    for i, device in enumerate( tl_factory.EnumerateDevices() ):
        devices.append( device )
        if verbose:
            print( f"({i})", device.GetFullName() )

    return devices

def get_device(fullname):
    tl_factory = pylon.TlFactory.GetInstance()
    for i, device in enumerate( tl_factory.EnumerateDevices() ):
        if device.GetFullname() == fullname:
            return device
    return None


@dataclass
class PylonCameraConfig(GenericCameraConfig):
    # idle_time : float = 1 / 300
    # fps : int = 30
    # queue_size : int = 2

    device : pylon.DeviceInfo
    # camera option
    camera_max_num_buffer : int
    exposure_time : float
    gain : float
    gamma : float
    black_level : float
    auto_exposure : bool
    auto_gain : bool
    auto_aoi_intensity : bool
    auto_aoi_whitebalance : int

    def _json_mapper(self, name, value):
        if name == "device":
            value = value.GetFullName()
            
        return value
    
    def _reverse_json_mapper(self, name, value):
        if name == "device":
            value = get_device(value)
        return value

class PylonCamera(GenericCamera):
    config : PylonCameraConfig
    camera : Optional[pylon.InstantCamera] = None
    # FRAME_HEADER_KEYS = ["time", "uuid", "time_stamp"]

    def __init__(self, config:PylonCameraConfig, name:Union[int, str], daemon:bool=True) -> None:
        self._is_running = False
        self._full_scale: int | None = None
        super().__init__(config=config, name=name, daemon=daemon)

        # self.camera_io_lock = threading.Lock()

        # self.config = config

        # self.queues = {}
        # self.peek_queue = collections.deque(maxlen=10) # this queue for component that need to get the latest image


        # self.camera.Open()
        # self._stop_event = threading.Event()
        # self._hold_event = threading.Event()
    
    def apply_camera_config(self):
        logging.info("Applying camera config")
        self._pause_grabbing()
        try:
            if self.config.auto_exposure:
                self.camera.ExposureAuto.Value = "Continuous" 
            else:
                self.camera.ExposureAuto.Value = "Off"
                self.camera.ExposureTimeAbs.Value = self.config.exposure_time

            if self.config.auto_gain:
                self.camera.GainAuto.Value = "Continuous" 
            else:
                self.camera.GainAuto.Value = "Off"
                # GainRaw and BlackLevelRaw are integer nodes: pylon refuses a float
                # ("Wrong number or type of arguments"), and every gain change from the
                # Deck, which arrives as 120.0, was rolled back (ITO-YSZ-01, 2026-12-09).
                self.camera.GainRaw.Value = int(round(self.config.gain))

            self.camera.MaxNumBuffer.Value = self.config.camera_max_num_buffer
            self.camera.GammaEnable.Value = True
            self.camera.Gamma.Value = self.config.gamma
            self.camera.BlackLevelRaw.Value = int(round(self.config.black_level))
            
            for aoi in self.camera.AutoFunctionAOISelector.GetSymbolics():
                self.camera.AutoFunctionAOISelector.SetValue(aoi)
                self.camera.AutoFunctionAOIUsageIntensity.SetValue(self.config.auto_aoi_intensity)
                self.camera.AutoFunctionAOIUsageWhiteBalance.SetValue(self.config.auto_aoi_whitebalance)
            
            self._resume_grabbing()
            logging.info("Apply camera config succ")

            return True, None
        except Exception as e:
            logging.warning(f"Apply camera config fail: {e}")

            return False, e


    def full_scale(self) -> int | None:
        return self._full_scale

    def _read_full_scale(self) -> int | None:
        """From the camera: its dynamic range if it has the node, else the bits in its
        pixel format (Mono8 -> 255, Mono12 / Mono12p -> 4095)."""
        try:
            node = getattr(self.camera, "PixelDynamicRangeMax", None)
            if node is not None and node.IsReadable():
                return int(node.Value)
        except Exception as e:
            logging.warning(f"[PylonCamera] no PixelDynamicRangeMax: {e}")
        try:
            bits = re.search(r"(\d+)", str(self.camera.PixelFormat.Value))
            return (1 << int(bits.group(1))) - 1 if bits else None
        except Exception as e:
            logging.warning(f"[PylonCamera] pixel format not read: {e}")
            return None

    def on_initiate(self, config:PylonCameraConfig):
        try:
            self.camera = get_camera(device=config.device)
            self.camera.Open()
            self._full_scale = self._read_full_scale()
            logging.info(f"[PylonCamera] open camera object: {self.camera}, full scale {self._full_scale}")
        except Exception as e:
            logging.error(f"Failed to open camera: {e}")
            self.camera = None
            raise e
        
    def _start_grabbing(self):
        pylon.AcquireContinuousConfiguration().OnOpened(self.camera)
        self.camera.StartGrabbing(pylon.GrabStrategy_UpcomingImage)

        # this would set the camera to run
        if self.camera.WaitForFrameTriggerReady(200, pylon.TimeoutHandling_ThrowException):
            self.camera.ExecuteSoftwareTrigger()
        logging.info("[PylonCamera] start grabbing")

    def _is_grabbing(self):
        return self.camera.IsGrabbing()

    def _stop_grabbing(self):
        # Stop the grabbing.
        self.camera.StopGrabbing()
        logging.info("[PylonCamera] stop grabbing")

    def _pause_grabbing(self):
        self.hold()
        self._on_hold_event.wait(5)

        if self._is_running:
            self._stop_grabbing()

    def _resume_grabbing(self):
        if self._is_running:
            self._start_grabbing()
        self.resume()

    def on_run(self):
        self._is_running = True
        self._start_grabbing()

    def on_grab(self):
        grabResult = self.camera.RetrieveResult(5000, pylon.TimeoutHandling_Return)
        frame_time = time.time()
        frame_uuid = str(uuid.uuid4())
        
        try:
            frame = grabResult.Array
        except Exception as e:
            # logging.error(e, exc_info=e)
            logging.error(e)
            return None
        
        if frame.ndim < 2 or frame.size == 0: return None # frame might be empty

        frame_header = {"time": str(frame_time),"uuid":frame_uuid, "time_stamp":str(datetime.datetime.fromtimestamp(frame_time))}
        content = (frame, frame_header)
        return content
    
    def is_camera_open(self):
        return self.camera is not None

    def on_stop(self):
        self._stop_grabbing()
        self._is_running = False
    # def register_queue(self, name):
    #     self.queues[name] = queue.Queue(maxsize=self.config.queue_size)
    #     return self.queues[name]
    
    # def remove_queue(self, name):
    #     return self.queues.pop(name)

    # def clear(self):
    #     for queue in self.queues.values():
    #         while not queue.Empty():
    #             queue.get()
    #     self.peek_queue.clear()

    # def is_new_frame_avaliable(self, frame_uuid):
    #     return frame_uuid != self.current_frame_uuid

    # def has_frame(self):
    #     with self.camera_io_lock:
    #         return len(self.frame_queue) > 0

    # def get_frame(self) -> tuple[np.ndarray | None, dict | None]:
    #     # return self.queue.get()
    #     with self.camera_io_lock:
    #         if len(self.peek_queue):
    #             # get the latest frame without popping                
    #             return self.peek_queue[0]
    #         return None, None

    # def run(self):
    #     # the camera would run indefinitely without being blocked by anything
    #     # the top of the queue would always be the latest frame
    #     self.camera.StartGrabbing(pylon.GrabStrategy_OneByOne)
    #     self.camera.StartGrabbing(pylon.GrabStrategy_LatestImageOnly)
    #     # continuous mode

    #     pylon.AcquireContinuousConfiguration().OnOpened(self.camera)
    #     self.camera.StartGrabbing(pylon.GrabStrategy_UpcomingImage)

    #     # this would set the camera to run
    #     if self.camera.WaitForFrameTriggerReady(200, pylon.TimeoutHandling_ThrowException):
    #         self.camera.ExecuteSoftwareTrigger()

    #     while True:
    #         stop_flag = self._stop_event.wait(self.config.idle_time)
    #         if stop_flag : break

    #         hold_flag = self._hold_event.wait(self.config.idle_time)
    #         if hold_flag : 
    #             time.sleep(self.config.idle_time * 10)
    #             continue

    #         if self.camera.GetGrabResultWaitObject().Wait(0):
    #         grabResult = self.camera.RetrieveResult(5000, pylon.TimeoutHandling_Return)
    #         frame_time = time.time()
    #         frame_uuid = str(uuid.uuid4())
            
    #         frame = grabResult.Array
    #         if frame.ndim < 2 or frame.size == 0: continue # frame might be empty

    #         frame_header = {"time": str(frame_time),"uuid":frame_uuid, "time_stamp":str(datetime.datetime.fromtimestamp(frame_time))}
    #         content = (frame, frame_header)

    #         print(content[0].dtype, content[0].shape)

    #         for name, queue in self.queues.items():
    #             if not queue.full():
    #                 queue.put( content )

    #         with self.camera_io_lock:
    #             self.peek_queue.appendleft( content )
    #             self.current_frame_uuid = frame_uuid

    #     # Stop the grabbing.
    #     self.camera.StopGrabbing()

    # def hold(self):
    #     logging.info(f"Pylon thread ({self.ident}) receives a hold signal")
    #     self._hold_event.set()

    # def resume(self):
    #     logging.info(f"Pylon thread ({self.ident}) receives a resume signal")
    #     self._hold_event.clear()

    # def stop(self):
    #     logging.info(f"Pylon thread ({self.ident}) receives a stop signal")
    #     self._stop_event.set()

    # @property
    # def frame_dims(self):
    #     return self.config.frame_dims
    
    # @property
    # def frame_metas(self):
    #     return self.FRAME_HEADER_KEYS

    def __del__(self):
        if self.camera:
            self.camera.Close()
