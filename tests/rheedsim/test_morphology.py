"""Refraction, facets, flat islands, partial depth and roughness, against closed forms.

T0: the library called directly, no node.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

pytest.importorskip("gemmi")

from lumi.contracts.payloads.simulation import (  # noqa: E402
    BeamSpec,
    Facet,
    Morphology,
    RenderSpec,
    RheedSimRequest,
    ScreenSpec,
    StructureSpec,
    SurfaceSpec,
)
from lumi.rheedsim import StructureStore, simulate  # noqa: E402
from lumi.rheedsim.geometry import wavelength  # noqa: E402
from lumi.rheedsim.kinematic import Kinematic, _depths, _Spread, _surface_face  # noqa: E402
from lumi.rheedsim.scene import build, form_factor  # noqa: E402
from lumi.rheedsim.surface import slab  # noqa: E402

#: The lab camera, unflipped: rows fall as the exit angle rises.
SCREEN = ScreenSpec(camera_length_mm=428.8, pixel_size_mm=0.1, width_px=720, height_px=540,
                    origin_x_px=360, origin_y_px=500)


def req(morphology, name="YSZ", normal=(1, 1, 1), azimuth=(1, -1, 0), deg=2.1, blur=0.0):
    return RheedSimRequest(structure=StructureSpec(name=name),
                           surface=SurfaceSpec(normal=list(normal), azimuth=list(azimuth)),
                           beam=BeamSpec(energy_kev=25.0, incidence_deg=deg), screen=SCREEN,
                           morphology=morphology,
                           render=RenderSpec(background=0, direct_beam=False, blur_px=blur))


def scene_of(morphology, **kw):
    r = req(morphology, **kw)
    return build(r, StructureStore(None).get(r.structure.name), SCREEN)


def rod(morphology, qz, **kw):
    """|A|^2 along the specular rod of SrTiO3(001)."""
    scene = scene_of(morphology, name="SrTiO3", normal=(0, 0, 1), azimuth=(1, 0, 0), **kw)
    (lat,) = Kinematic()._lattices(scene, _surface_face(scene), np.zeros((2, 1)), qz,
                                   _Spread(1e-4, 1e-4, 0.0), 0.03)
    return lat.table[lat.index[-lat.m0, -lat.n0]].astype(float)


QZ = np.linspace(6.5, 11.0, 1200)


@pytest.mark.parametrize("layers", [1, 2, 5])
def test_a_slab_is_the_sum_over_its_atoms(layers):
    scene = scene_of(Morphology(layers=layers, debye_waller_b=0.0), name="SrTiO3", normal=(0, 0, 1),
                     azimuth=(1, 0, 0))
    pos, idx = slab(scene.cell, scene.top, layers)
    assert len(pos) == 5 * layers
    z = (scene.R @ pos.T)[2]
    kz_in = scene.k * math.sin(scene.theta)
    mu = scene.attenuation(kz_in, QZ - kz_in)
    s2 = QZ ** 2 / (16 * math.pi ** 2)
    A = sum(form_factor(scene.crystal.sites[i].element, s2) * np.exp((1j * QZ + mu) * h) for i, h in zip(idx, z))
    np.testing.assert_allclose(rod(Morphology(layers=layers, debye_waller_b=0.0), QZ), np.abs(A) ** 2, rtol=1e-4)


def test_depths_add_by_intensity():
    three, four = (rod(Morphology(layers=n), QZ) for n in (3, 4))
    np.testing.assert_allclose(rod(Morphology(layers=3.25), QZ), 0.75 * three + 0.25 * four, rtol=1e-5)
    spread = _depths(6, 2)
    assert sum(w for _, w in spread) == pytest.approx(1)
    assert sum(n * w for n, w in spread) == pytest.approx(6, abs=0.1)
    assert min(n for n, _ in _depths(1.5, 3)) == 1
    with pytest.raises(ValueError, match="layers_sigma is the spread"):
        Morphology(layers_sigma=1)


def test_roughness_spares_the_bragg_points_and_weakens_the_rest():
    beta, a = 0.4, 3.905
    ratio = rod(Morphology(roughness_beta=beta), QZ) / rod(Morphology(), QZ)
    at = lambda order: ratio[np.argmin(np.abs(QZ - 2 * math.pi * order / a))]  # noqa: E731
    assert at(5) == pytest.approx(1, abs=0.01)
    assert at(5.5) == pytest.approx(((1 - beta) / (1 + beta)) ** 2, rel=0.01)


def test_refraction_moves_the_maxima_and_not_the_rods():
    V0 = 15.0
    k = 2 * math.pi / wavelength(25.0)
    U = (2 * math.pi / wavelength(25.0 + V0 / 1000)) ** 2 - k ** 2
    kz_in = k * math.sin(math.radians(2.1))
    plain, _ = simulate(req(Morphology(terrace_nm=2)), image=False)
    bent, _ = simulate(req(Morphology(terrace_nm=2, inner_potential_v=V0)), image=False)

    rods = [{s.label: (s.x_px, s.y_px) for s in m.spots if s.kind == "rod"} for m in (plain, bent)]
    assert rods[0] == rods[1]

    def rows(meta):
        return {s.label: s.y_px for s in meta.spots if s.kind == "streak_max" and abs(s.q[1]) < 1e-6}
    d = 2 * math.pi * math.sqrt(3) / 5.139  # 1/A between the orders of YSZ (111)
    before, after = rows(plain), rows(bent)
    assert after
    for label, row in after.items():
        order = int(label.split()[0])
        kz = math.sqrt((order * d - math.sqrt(kz_in ** 2 + U)) ** 2 - U)
        expected = 500 - 4288 * kz / math.sqrt(k ** 2 - kz ** 2)
        assert row == pytest.approx(expected, abs=6), label  # attenuation leans a maximum a little
        if label in before:
            assert row > before[label] + 20  # towards the shadow edge


def test_a_grazing_exit_is_dimmed_by_an_inner_potential():
    scene = scene_of(Morphology(inner_potential_v=15))
    root_u = math.sqrt(scene.U)
    # |2 kz / (kz + kz')|^2 with kz'^2 = kz^2 + U; at kz = sqrt(U), kz' = sqrt(2 U).
    t2 = scene.transmitted(np.array([0.0, root_u, 100 * root_u]))
    np.testing.assert_allclose(t2, [0, (2 / (1 + math.sqrt(2))) ** 2, 1], atol=1e-4)
    assert (scene_of(Morphology()).transmitted(np.array([0.0, 1.0])) == 1).all()


def test_a_wave_goes_in_and_out_of_a_face_unchanged():
    scene = scene_of(Morphology(inner_potential_v=15))
    n = np.array([0.3, 0.5, 0.0])
    n[2] = math.sqrt(1 - n @ n)
    k = scene.screen.k_out(np.array([100.0, 360.0]), np.array([50.0, 300.0]), scene.k)
    inner = scene.inside(k, n)
    np.testing.assert_allclose((inner ** 2).sum(axis=0), scene.k ** 2 + scene.U)
    np.testing.assert_allclose(np.cross(inner.T, n), np.cross(k.T, n), atol=1e-9)
    np.testing.assert_allclose(scene.outside(inner, n), k)
    # Too shallow inside to leave at all.
    assert np.isnan(scene.outside(np.array([[scene.k], [0.0], [0.5 * math.sqrt(scene.U)]]),
                                  np.array([0.0, 0.0, 1.0]))).any()


@pytest.mark.parametrize("facets", [[], [Facet(normal=[0, 0, 1]), Facet(normal=[1, 1, -1])]])
def test_refracted_transmission_spots_are_drawn_where_they_are_listed(facets):
    for f in facets:
        f.strength = 1e-3  # the spots, not the facets' own rods
    meta, img = simulate(req(Morphology(islands=1, island_nm=8, inner_potential_v=15, facets=facets)))
    spots = [s for s in meta.spots if s.kind == "bulk" and s.in_view and s.intensity > 0.2
             and 10 < s.x_px < 710 and 10 < s.y_px < 480]
    assert spots
    for s in spots:
        y, x = round(s.y_px), round(s.x_px)
        patch = img[y - 8:y + 9, x - 8:x + 9]
        dy, dx = np.unravel_index(patch.argmax(), patch.shape)
        assert math.hypot(dy - 8, dx - 8) <= 5 and patch.max() > 0.02, s.label


def test_flat_islands_draw_their_spots_out_vertically():
    def widths(height):
        meta, img = simulate(req(Morphology(islands=1, island_nm=8, island_height_nm=height)))
        s = max((s for s in meta.spots if s.kind == "bulk" and 60 < s.x_px < 660 and 60 < s.y_px < 440),
                key=lambda s: s.intensity)
        y, x = round(s.y_px), round(s.x_px)
        p = img[y - 40:y + 41, x - 20:x + 21]
        fwhm = lambda v: (v > v.max() / 2).sum()  # noqa: E731
        return fwhm(p.max(axis=0)), fwhm(p.max(axis=1))
    across, up = widths(None)
    assert abs(across - up) <= 2
    flat_across, flat_up = widths(2.0)
    assert abs(flat_across - across) <= 1
    assert flat_up == pytest.approx(4 * up, rel=0.25)


@pytest.mark.parametrize("facet, tilt", [((0, 0, 1), 35.26), ((1, 1, -1), 70.53 - 90)])
def test_a_facets_rods_run_along_its_normal_through_the_bulk_points(facet, tilt):
    """(001) is 54.7 deg off (111), so its rods rise 35.3 deg from horizontal; along
    [1-10] both facet normals lie in the screen's plane."""
    meta, img = simulate(req(Morphology(islands=1, island_nm=6, facets=[Facet(normal=list(facet))])))
    spots = [s for s in meta.spots if s.kind == "facet"]
    assert spots and all(s.label.endswith(f"on ({' '.join(map(str, facet))})") for s in spots)
    assert all(s.laue_zone is None for s in spots)

    scene = scene_of(Morphology())
    n = scene.R @ np.array(facet, dtype=float)
    n /= np.linalg.norm(n)
    basis = 2 * math.pi / 5.139
    for s in spots:
        q = np.array(s.q)
        # Somewhere along n from q there is a reciprocal point of the fcc lattice.
        t = np.linspace(-3, 3, 6001)
        hkl = (scene.R.T @ (q[:, None] + n[:, None] * t)) / basis
        near = np.rint(hkl)
        fcc = np.ptp(near % 2, axis=0) == 0
        assert (np.abs(hkl - near).max(axis=0)[fcc] < 0.02).any(), s.label

    # On the picture: the streak through the brightest spot, away from the bulk spots.
    s = max((s for s in spots if 80 < s.x_px < 640 and 80 < s.y_px < 420), key=lambda s: s.intensity)
    y, x = round(s.y_px), round(s.x_px)
    p = img[y - 40:y + 41, x - 40:x + 41].astype(float)
    Y, X = np.mgrid[40:-41:-1, -40:41]
    p = np.where((X ** 2 + Y ** 2 < 40 ** 2) & (p > 0.05 * p.max()), p, 0)
    X, Y = X - (p * X).sum() / p.sum(), Y - (p * Y).sum() / p.sum()
    angle = 0.5 * math.degrees(math.atan2(2 * (p * X * Y).sum(), (p * X * X).sum() - (p * Y * Y).sum()))
    assert abs(angle) == pytest.approx(abs(tilt), abs=4)


def test_one_facet_is_one_tilt_sense():
    """The mirror image needs the mirror facet: seen along [1-10], none of (001)'s
    waves leave below its own shadow line."""
    _, img = simulate(req(Morphology(islands=1, island_nm=6, facets=[Facet(normal=[0, 0, 1], strength=10)])))
    left, right = img[:, :360].sum(), img[:, 361:].sum()
    assert max(left, right) > 3 * min(left, right)


@pytest.mark.parametrize("normal, match", [
    ((0, 0, -1), "does not face up"), ((1, 1, 1), "is the surface itself"), ((0, 0, 0), "cannot be 0 0 0")])
def test_a_facet_that_is_none_is_refused(normal, match):
    with pytest.raises(ValueError, match=match):
        simulate(req(Morphology(islands=1, facets=[Facet(normal=list(normal))])), image=False)


def test_facets_without_islands_say_so():
    meta, _ = simulate(req(Morphology(facets=[Facet(normal=[0, 0, 1])])), image=False)
    assert any("set islands above 0" in w for w in meta.warnings)
    assert not any(s.kind == "facet" for s in meta.spots)


def test_facets_of_no_strength_leave_the_islands_as_they_were():
    plain = Morphology(islands=1, inner_potential_v=15)
    off = Morphology(islands=1, inner_potential_v=15, facets=[Facet(normal=[0, 0, 1], strength=0)])
    (_, a), (_, b) = simulate(req(plain)), simulate(req(off))
    assert a.max() == 1
    np.testing.assert_array_equal(a, b)


@pytest.mark.parametrize("volts", [0, 15])
def test_facets_sharing_a_plane_list_each_spot_once(volts):
    def run(*facets):
        return simulate(req(Morphology(islands=1, island_nm=6, inner_potential_v=volts, facets=list(facets))))

    def places(meta):
        return sorted((s.kind, s.label, round(s.x_px, 2), round(s.y_px, 2)) for s in meta.spots
                      if s.kind in ("bulk", "facet"))

    one, image = run(Facet(normal=[0, 0, 1], strength=2))
    twice, image_twice = run(Facet(normal=[0, 0, 1]), Facet(normal=[0, 0, 1]))
    assert places(twice) == places(one) and len(set(places(one))) == len(places(one))
    np.testing.assert_allclose(image_twice, image, atol=1e-5)
    # Two sizes on one plane is a mix worth asking for: both drawn, each place listed once.
    mixed, image_mixed = run(Facet(normal=[0, 0, 1], size_nm=3), Facet(normal=[0, 0, 1], size_nm=12))
    assert places(mixed) == places(one)
    assert np.abs(image_mixed - image).max() > 0.01
    # Different planes still refract their own copies.
    both, _ = run(Facet(normal=[0, 0, 1]), Facet(normal=[1, 1, -1]))
    assert len(set(places(both))) == len(places(both)) > len(places(one))
