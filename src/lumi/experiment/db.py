"""Growth provenance: substrate, project, experiment and recording history.

Ported near-verbatim from ~/Projects/OperationsNotebooks/src/db.py -- the schema and
queries are unchanged (an existing growth.db from the old notebook driver should open
and read fine against this), and it was already properly async (aiosqlite) unlike a
lot of the driver code around it. The only real change: the path is no longer a bare
"growth.db" default the caller has to know to override -- it comes from
settings.experiment.growth_db_path, and connect() makes sure the parent directory
exists rather than failing on a path like "cfg/growth.db" in a fresh checkout.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from lumi.experiment.pyrometer import emissivity_for_experiment

import aiosqlite

#: How SQLite's CURRENT_TIMESTAMP writes a time: UTC, second resolution, and -- the
#: property the time-window filters lean on -- lexically sortable, so a string
#: comparison in SQL is a chronological one.
_SQLITE_UTC = "%Y-%m-%d %H:%M:%S"


def utc_now() -> str:
    """A CURRENT_TIMESTAMP-shaped string, for the columns a migration added.

    `ALTER TABLE ... ADD COLUMN` will not accept CURRENT_TIMESTAMP as a default (SQLite
    requires a constant there), so a column added to an existing growth.db has no
    default at all. Writing the value explicitly is what keeps a migrated database and
    a freshly created one storing the same thing.
    """
    return datetime.now(timezone.utc).strftime(_SQLITE_UTC)


def to_epoch(value) -> float | None:
    """Any timestamp this schema stores -> epoch seconds, the one form on the wire.

    The schema grew two conventions: `step` holds epoch floats (the journal passes
    `time.time()` straight through), everything else holds CURRENT_TIMESTAMP text. A
    client should not have to know which table a field came from to sort it, so every
    payload carries epoch and this is the single place the two meet.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("T", " ")
    # Trailing 'Z', an offset, or fractional seconds all show up in rows written by
    # hand or by an older tool; parse what we can and give up quietly rather than
    # failing a listing over one malformed cell.
    for fmt in (_SQLITE_UTC, "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.rstrip("Z"), fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def to_iso(value) -> str | None:
    """The same instant as `to_epoch`, spelled for a human.

    Every timestamped payload carries both. They are two renderings of one stored
    column rather than two stored columns, so there is nothing for them to disagree
    about, and a UI gets a sortable number and a printable string without parsing.
    """
    epoch = to_epoch(value)
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def from_epoch(value: float | None) -> str | None:
    """Epoch seconds -> the stored text form, so a wire-side `since` can be compared
    against a CURRENT_TIMESTAMP column without converting every row."""
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime(_SQLITE_UTC)


def column(row, name: str, default=None):
    """One column of an aiosqlite.Row by name, tolerating its absence.

    growth.db is migrated in place and a node can be pointed at a database an older
    build wrote, so a column the current payload wants may genuinely not be there. A
    listing that renders the row without it beats one that raises.
    """
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


class GrowthDB:
    def __init__(self, db_path: str = "growth.db", logger: logging.Logger | None = None) -> None:
        self.db_path = db_path
        self.conn: aiosqlite.Connection | None = None
        self.logger = logger or logging.getLogger(__name__)

    async def connect(self) -> None:
        parent = Path(self.db_path).parent
        if str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.db_path)
        # Rows stay index-addressable (every reader here and in handlers.py predates
        # this and reads positionally) but gain name access, which is what keeps the
        # CRUD readers below from being a wall of magic numbers.
        self.conn.row_factory = aiosqlite.Row

    async def create_database(self) -> None:
        """Create the schema if it does not already exist."""
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS substrate (
                substrate_id INTEGER PRIMARY KEY,
                substrate_uuid VARCHAR(100) NOT NULL,
                materials VARCHAR(100) NOT NULL,
                orientation VARCHAR(50),
                height FLOAT,
                width FLOAT,
                thickness FLOAT,
                pixel_spacing FLOAT,
                positions TEXT,
                manufacture VARCHAR(50),
                manufacture_date VARCHAR(50),
                substrate_name TEXT,
                -- 'active' or 'retired'. A substrate record is never deleted: a
                -- mistaken registration is retired, which hides it from listings
                -- while leaving whatever was journalled against it intact.
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                substrate_created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS project (
                project_id INTEGER PRIMARY KEY,
                project_name VARCHAR(100) NOT NULL,
                description TEXT,
                project_created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                state VARCHAR(20) NOT NULL DEFAULT 'active'
            );

            CREATE TABLE IF NOT EXISTS experiment (
                experiment_id INTEGER PRIMARY KEY,
                experiment_uuid VARCHAR(100),
                substrate_id INTEGER,
                project_id INTEGER,
                is_pixel BOOLEAN DEFAULT FALSE,
                pixel_location INTEGER,
                temperature FLOAT,
                pressure FLOAT,
                laser_power FLOAT,
                laser_pulse_rate FLOAT,
                target_material VARCHAR(100),
                num_pulse INTEGER,
                do_preablation BOOLEAN DEFAULT FALSE,
                preablation_pulse INTEGER,
                preablation_frequency INTEGER,
                before_experiment_waittime FLOAT,
                after_experiment_waittime FLOAT,
                ramp_rate FLOAT,
                experiment_created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                pyrometer_emissivity FLOAT,
                laser_source_energy FLOAT,
                laser_meter_ratio FLOAT,
                sequence_name VARCHAR(100),
                sequence_version INTEGER,
                sequence_hash VARCHAR(32),
                sequence_run_id VARCHAR(40),
                FOREIGN KEY (substrate_id) REFERENCES substrate(substrate_id),
                FOREIGN KEY (project_id) REFERENCES project(project_id)
            );

            CREATE TABLE IF NOT EXISTS record (
                record_id INTEGER PRIMARY KEY,
                record_uuid VARCHAR(100),
                experiment_id INTEGER,
                record_name VARCHAR(100),
                record_created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                FOREIGN KEY (experiment_id) REFERENCES experiment(experiment_id)
            );

            -- What exists: one row per physical specimen, as a tree.
            -- A bare substrate is the root (parent NULL, kind 'substrate'); each
            -- growable position is a child; a piece cleaved off a grown position is a
            -- child of that. `pixel_index` is NULL for a single-deposition sample that
            -- covers the whole substrate, which is what lets the pixel and non-pixel
            -- paths stop being two different code paths.
            CREATE TABLE IF NOT EXISTS sample (
                sample_id INTEGER PRIMARY KEY,
                sample_uuid VARCHAR(100) NOT NULL,
                parent_sample_id INTEGER,
                substrate_id INTEGER NOT NULL,
                kind VARCHAR(20) NOT NULL DEFAULT 'position',
                pixel_index INTEGER,
                position_mm FLOAT,
                sample_name TEXT,
                state VARCHAR(20) NOT NULL DEFAULT 'planned',
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (parent_sample_id) REFERENCES sample(sample_id),
                FOREIGN KEY (substrate_id) REFERENCES substrate(substrate_id)
            );

            -- Calibrations the driver has learned, by name (e.g. center_mask_pos),
            -- so a node restart keeps them rather than falling back to settings.
            -- One row per name, the latest; how it got there is in the step journal.
            CREATE TABLE IF NOT EXISTS calibration (
                name VARCHAR(100) PRIMARY KEY,
                value REAL NOT NULL,
                source VARCHAR(100),
                set_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- A run of the chamber, from node start to node stop. Steps chain within
            -- one of these rather than per sample, because plenty of what happens --
            -- alignment, a gas change, warming up with nothing loaded -- belongs to
            -- the chamber and not to any specimen.
            CREATE TABLE IF NOT EXISTS chamber_session (
                session_id INTEGER PRIMARY KEY,
                session_uuid VARCHAR(100) NOT NULL,
                node_instance VARCHAR(100),
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ended_at TIMESTAMP
            );

            -- What happened. Append-only, written by the journal hooks, never edited
            -- by hand. `parent_step_id` is the previous step of the same session, so a
            -- session reads back as a chain.
            CREATE TABLE IF NOT EXISTS step (
                step_id INTEGER PRIMARY KEY,
                step_uuid VARCHAR(100) NOT NULL,
                session_id INTEGER,
                parent_step_id INTEGER,
                sample_id INTEGER,
                kind VARCHAR(100) NOT NULL,
                params TEXT,
                result TEXT,
                ok BOOLEAN,
                error TEXT,
                actor VARCHAR(100),
                source VARCHAR(100),
                started_at TIMESTAMP NOT NULL,
                ended_at TIMESTAMP,
                FOREIGN KEY (session_id) REFERENCES chamber_session(session_id),
                FOREIGN KEY (parent_step_id) REFERENCES step(step_id),
                FOREIGN KEY (sample_id) REFERENCES sample(sample_id)
            );

            -- What it measured. The BO metric is one kind among many; ex-situ results
            -- (XRD, AFM, PFM, transport) get a row here too.
            CREATE TABLE IF NOT EXISTS measurement (
                measurement_id INTEGER PRIMARY KEY,
                sample_id INTEGER NOT NULL,
                step_id INTEGER,
                experiment_id INTEGER,
                kind VARCHAR(50) NOT NULL,
                value FLOAT,
                detail TEXT,
                -- JSON list of MeasurementSeries: curves (an XRD scan, R(T)) that are
                -- the measurement, as opposed to the scalars in `detail`.
                series TEXT,
                source VARCHAR(100),
                record_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                -- The growth (and layer) it measures, when known; experiment_id is
                -- the old link, kept for measurements made before growths existed.
                growth_id INTEGER,
                layer_id INTEGER,
                FOREIGN KEY (sample_id) REFERENCES sample(sample_id),
                FOREIGN KEY (step_id) REFERENCES step(step_id),
                FOREIGN KEY (experiment_id) REFERENCES experiment(experiment_id),
                FOREIGN KEY (record_id) REFERENCES record(record_id)
            );

            -- Files attached to a measurement: the instrument's raw file, an AFM
            -- image, a map. The bytes live on disk under the node's measurement-files
            -- folder (`stored_path` is relative to it); this is the index. Kept even if
            -- nothing here can parse the file -- it is the original record.
            CREATE TABLE IF NOT EXISTS measurement_file (
                file_id INTEGER PRIMARY KEY,
                file_uuid VARCHAR(100) NOT NULL,
                measurement_id INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                media_type VARCHAR(100),
                size_bytes INTEGER NOT NULL,
                sha256 VARCHAR(64) NOT NULL,
                stored_path TEXT NOT NULL,
                role VARCHAR(50) NOT NULL DEFAULT 'raw',
                description TEXT,
                meta TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                FOREIGN KEY (measurement_id) REFERENCES measurement(measurement_id)
            );

            -- The chamber's maintenance history: a gauge re-zeroed, the pyrometer
            -- recalibrated, the bypass valve re-homed, a bake. Belongs to the chamber,
            -- not to any sample, and is a change point: a reading taken before it was
            -- on the old calibration (get_growth's maintenance_since). Times are epoch
            -- seconds, like growth's, so the two compare directly; `occurred_at` is
            -- when it was done (back-filled entries say so), `created_at` when logged.
            CREATE TABLE IF NOT EXISTS maintenance_event (
                maintenance_id INTEGER PRIMARY KEY,
                maintenance_uuid VARCHAR(100) NOT NULL,
                -- NOCASE: 'CDG10' and 'cdg10' are the same gauge in filters and the index.
                equipment VARCHAR(100) NOT NULL COLLATE NOCASE,
                kind VARCHAR(50) NOT NULL COLLATE NOCASE,
                occurred_at REAL NOT NULL,
                title TEXT,
                notes TEXT,
                detail TEXT,
                actor VARCHAR(100),
                created_at REAL NOT NULL,
                state VARCHAR(20) NOT NULL DEFAULT 'active'
            );

            -- Files attached to a maintenance entry (calibration data, a plot, a
            -- write-up), kept like measurement files: the bytes on disk under the
            -- maintenance-files folder, this the index.
            CREATE TABLE IF NOT EXISTS maintenance_file (
                file_id INTEGER PRIMARY KEY,
                file_uuid VARCHAR(100) NOT NULL,
                maintenance_id INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                media_type VARCHAR(100),
                size_bytes INTEGER NOT NULL,
                sha256 VARCHAR(64) NOT NULL,
                stored_path TEXT NOT NULL,
                role VARCHAR(50) NOT NULL DEFAULT 'data',
                description TEXT,
                meta TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                FOREIGN KEY (maintenance_id) REFERENCES maintenance_event(maintenance_id)
            );

            -- A still from the chamber or RHEED camera at a stage of a growth. The
            -- frame is kept twice under the snapshots folder (`*_path` relative to
            -- it): losslessly as .npy, and as a JPEG to look at.
            CREATE TABLE IF NOT EXISTS snapshot (
                snapshot_id INTEGER PRIMARY KEY,
                snapshot_uuid VARCHAR(100) NOT NULL,
                session_id INTEGER,
                sample_id INTEGER,
                camera VARCHAR(20) NOT NULL,
                stage VARCHAR(20) NOT NULL,
                note TEXT,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                dtype VARCHAR(20) NOT NULL,
                channels INTEGER NOT NULL DEFAULT 1,
                pixel_min REAL,
                pixel_max REAL,
                raw_path TEXT NOT NULL,
                raw_bytes INTEGER NOT NULL,
                raw_sha256 VARCHAR(64) NOT NULL,
                jpeg_path TEXT NOT NULL,
                jpeg_bytes INTEGER NOT NULL,
                taken_at TIMESTAMP NOT NULL,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                FOREIGN KEY (sample_id) REFERENCES sample(sample_id)
            );

            -- The daily laser test: the excimer at a fixed HV into the meter at Clear.
            -- meter_mj / source_mj is what reaches the meter per mJ the laser says it
            -- puts out; a deposition sets the excimer's energy to the wanted meter
            -- energy divided by it. One row per test, never edited.
            CREATE TABLE IF NOT EXISTS laser_test (
                test_id INTEGER PRIMARY KEY,
                tested_at REAL NOT NULL,
                hv_kv REAL NOT NULL,
                pulses INTEGER,
                rate_hz REAL,
                fired_by VARCHAR(20),
                source_mj REAL NOT NULL,
                meter_mj REAL NOT NULL,
                ratio REAL NOT NULL,
                actor TEXT
            );

            -- How much to pre-ablate each target, by material (targets move between
            -- slots). Set once, after asking the person; num_pulse 0 = never.
            CREATE TABLE IF NOT EXISTS target_preablation (
                target_material VARCHAR(100) PRIMARY KEY,
                num_pulse INTEGER NOT NULL,
                frequency REAL NOT NULL,
                set_by TEXT,
                set_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- Step lists for pld-service to run (RunSequence). A version never changes:
            -- saving different steps under a name adds the next version. A person
            -- approves one exact version once; after that it runs without one.
            CREATE TABLE IF NOT EXISTS sequence (
                sequence_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(100) NOT NULL,
                version INTEGER NOT NULL,
                steps_json TEXT NOT NULL,
                content_hash VARCHAR(32) NOT NULL,
                description TEXT,
                saved_by TEXT,
                saved_at REAL NOT NULL,
                approved_by TEXT,
                approved_at REAL,
                UNIQUE (name, version)
            );

            -- The growth record: what was grown on a sample, as it happened. Written by
            -- the driver (lumi.experiment.growth.GrowthRecorder) at each fire, never by
            -- the agent, so a growth that failed halfway is still on record.
            --
            -- growth: one run. A sequence run, or the depositions made on one sample
            -- (a bilayer from two perform_deposition calls is one growth, whatever
            -- recordings they were under), or fires made on the chamber outside any deposition op ('manual').
            -- Times are epoch seconds, as in `step`.
            CREATE TABLE IF NOT EXISTS growth (
                growth_id INTEGER PRIMARY KEY,
                growth_uuid VARCHAR(100) NOT NULL,
                kind VARCHAR(20) NOT NULL,
                sample_id INTEGER,
                substrate_id INTEGER,
                pixel_index INTEGER,
                project_id INTEGER,
                sequence_id INTEGER,
                sequence_name VARCHAR(100),
                sequence_version INTEGER,
                sequence_hash VARCHAR(32),
                run_id VARCHAR(40),
                -- What was asked, as JSON: the ops that made it, the heater's goal and
                -- ramp at the start. The measured side is in the layers and trains.
                request TEXT,
                started_at REAL NOT NULL,
                ended_at REAL,
                -- running, ok, failed, cancelled; interrupted = the node stopped
                -- under it; migrated = rebuilt from an `experiment` row.
                outcome VARCHAR(20) NOT NULL DEFAULT 'running',
                message TEXT,
                is_dryrun BOOLEAN NOT NULL DEFAULT 0,
                no_sample BOOLEAN NOT NULL DEFAULT 0,
                sample_zero REAL,
                pyrometer_emissivity REAL,
                laser_test_id INTEGER,
                laser_meter_ratio REAL,
                laser_source_mj REAL,
                laser_meter_mj REAL,
                actor TEXT,
                notes TEXT,
                state VARCHAR(20) NOT NULL DEFAULT 'active',
                FOREIGN KEY (sample_id) REFERENCES sample(sample_id),
                FOREIGN KEY (substrate_id) REFERENCES substrate(substrate_id),
                FOREIGN KEY (project_id) REFERENCES project(project_id),
                FOREIGN KEY (laser_test_id) REFERENCES laser_test(test_id)
            );

            -- growth_layer: one material in the film, bottom-up within its growth:
            -- consecutive deposition fires on one material merge into it.
            -- `legacy_experiment_id` is the `experiment` row it was, or was also
            -- written as: the pyrometer's emissivity rule and old measurements key on it.
            CREATE TABLE IF NOT EXISTS growth_layer (
                layer_id INTEGER PRIMARY KEY,
                growth_id INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                step_id INTEGER,
                legacy_experiment_id INTEGER,
                target_id VARCHAR(20),
                material VARCHAR(100),
                num_pulse INTEGER NOT NULL DEFAULT 0,
                rate_hz REAL,
                meter_mj REAL,
                source_mj REAL,
                started_at REAL,
                ended_at REAL,
                -- At its first fire.
                temperature REAL,
                pressure REAL,
                sample_angle REAL,
                mask_position REAL,
                -- Over its fires (each train's start and end).
                temperature_min REAL,
                temperature_max REAL,
                pressure_min REAL,
                pressure_max REAL,
                FOREIGN KEY (growth_id) REFERENCES growth(growth_id),
                FOREIGN KEY (step_id) REFERENCES step(step_id),
                FOREIGN KEY (legacy_experiment_id) REFERENCES experiment(experiment_id),
                UNIQUE (growth_id, seq)
            );

            -- growth_train: one fire. kind 'deposition' (shutter away, part of a layer)
            -- or 'preablation' (shutter in front, layer_id NULL).
            CREATE TABLE IF NOT EXISTS growth_train (
                train_id INTEGER PRIMARY KEY,
                growth_id INTEGER NOT NULL,
                layer_id INTEGER,
                seq INTEGER NOT NULL,
                kind VARCHAR(20) NOT NULL,
                step_id INTEGER,
                target_id VARCHAR(20),
                material VARCHAR(100),
                pulses_requested INTEGER,
                pulses_fired INTEGER NOT NULL DEFAULT 0,
                rate_hz REAL,
                shutter_away BOOLEAN,
                started_at REAL,
                ended_at REAL,
                sample_angle REAL,
                mask_start REAL,
                mask_end REAL,
                temperature_start REAL,
                temperature_end REAL,
                pressure_start REAL,
                pressure_end REAL,
                excimer_mj REAL,
                ok BOOLEAN NOT NULL DEFAULT 1,
                FOREIGN KEY (growth_id) REFERENCES growth(growth_id),
                FOREIGN KEY (layer_id) REFERENCES growth_layer(layer_id),
                FOREIGN KEY (step_id) REFERENCES step(step_id)
            );

            -- The recordings of a growth, by name: storage finds the file wherever it
            -- is kept now, so no path is stored.
            CREATE TABLE IF NOT EXISTS growth_recording (
                growth_id INTEGER NOT NULL,
                record_name VARCHAR(200) NOT NULL,
                record_uuid VARCHAR(100),
                added_at REAL NOT NULL,
                PRIMARY KEY (growth_id, record_name),
                FOREIGN KEY (growth_id) REFERENCES growth(growth_id)
            );

            -- One row per one-time data migration that has run, so it never runs twice.
            CREATE TABLE IF NOT EXISTS schema_migration (
                name VARCHAR(100) PRIMARY KEY,
                done_at REAL NOT NULL,
                detail TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_growth_sample ON growth(sample_id, started_at);
            CREATE INDEX IF NOT EXISTS idx_growth_substrate ON growth(substrate_id, started_at);
            CREATE INDEX IF NOT EXISTS idx_growth_run ON growth(run_id);
            CREATE INDEX IF NOT EXISTS idx_layer_growth ON growth_layer(growth_id, seq);
            CREATE INDEX IF NOT EXISTS idx_layer_step ON growth_layer(step_id);
            CREATE INDEX IF NOT EXISTS idx_layer_legacy ON growth_layer(legacy_experiment_id);
            CREATE INDEX IF NOT EXISTS idx_train_growth ON growth_train(growth_id, seq);
            CREATE INDEX IF NOT EXISTS idx_train_step ON growth_train(step_id);
            CREATE INDEX IF NOT EXISTS idx_growth_recording_name ON growth_recording(record_name);
            CREATE INDEX IF NOT EXISTS idx_meas_file ON measurement_file(measurement_id);
            CREATE INDEX IF NOT EXISTS idx_maint_equipment ON maintenance_event(equipment, occurred_at);
            CREATE INDEX IF NOT EXISTS idx_maint_time ON maintenance_event(occurred_at);
            CREATE INDEX IF NOT EXISTS idx_maint_file ON maintenance_file(maintenance_id);
            CREATE INDEX IF NOT EXISTS idx_snapshot_sample ON snapshot(sample_id, taken_at);
            CREATE INDEX IF NOT EXISTS idx_snapshot_session ON snapshot(session_id, taken_at);
            CREATE INDEX IF NOT EXISTS idx_substrate_uuid ON substrate(substrate_uuid);
            CREATE INDEX IF NOT EXISTS idx_experiment_uuid ON experiment(experiment_uuid);
            CREATE INDEX IF NOT EXISTS idx_record_uuid ON record(record_uuid);
            CREATE INDEX IF NOT EXISTS idx_step_session ON step(session_id, started_at);
            CREATE INDEX IF NOT EXISTS idx_step_kind ON step(kind, started_at);
            CREATE INDEX IF NOT EXISTS idx_step_sample ON step(sample_id, started_at);
            CREATE INDEX IF NOT EXISTS idx_sample_substrate ON sample(substrate_id);
            CREATE INDEX IF NOT EXISTS idx_sample_parent ON sample(parent_sample_id);
            CREATE INDEX IF NOT EXISTS idx_meas_sample ON measurement(sample_id);
            """
        )
        await self.conn.commit()
        await self._migrate()
        self.logger.info("growth database ready at %s", self.db_path)

    #: Columns added after the schema above first shipped, as
    #: {table: {column: declaration}}. `CREATE TABLE IF NOT EXISTS` is a no-op on a
    #: database that already has the table, so a growth.db opened from an earlier
    #: version would otherwise be missing them and fail on the first read.
    #: `state` carries a constant default, which ALTER TABLE accepts. The `*_created_at`
    #: columns cannot (CURRENT_TIMESTAMP is not constant), so they arrive bare and
    #: `add_substrate`/`add_recording` write the value explicitly -- see utc_now().
    #: Rows that predate the column keep NULL, which reads back as "registered before
    #: this was recorded" rather than as a fabricated date.
    _ADDED_COLUMNS: dict[str, dict[str, str]] = {
        "substrate": {"state": "VARCHAR(20) NOT NULL DEFAULT 'active'",
                      "substrate_created_at": "TIMESTAMP"},
        "project": {"state": "VARCHAR(20) NOT NULL DEFAULT 'active'"},
        "experiment": {"state": "VARCHAR(20) NOT NULL DEFAULT 'active'",
                       "pyrometer_emissivity": "FLOAT", "laser_source_energy": "FLOAT",
                       "laser_meter_ratio": "FLOAT", "sequence_name": "VARCHAR(100)",
                       "sequence_version": "INTEGER", "sequence_hash": "VARCHAR(32)",
                       "sequence_run_id": "VARCHAR(40)"},
        "record": {"state": "VARCHAR(20) NOT NULL DEFAULT 'active'",
                   "record_created_at": "TIMESTAMP"},
        "measurement": {"state": "VARCHAR(20) NOT NULL DEFAULT 'active'",
                        "series": "TEXT", "growth_id": "INTEGER", "layer_id": "INTEGER"},
    }

    async def _migrate(self) -> None:
        """Bring an existing database up to the current schema, idempotently.

        Deliberately additive only: new columns with a default, never a drop or a
        rename. The lab's growth.db is the record of every growth ever run on this
        chamber and there is no restore path, so a migration that can only append is
        worth more than one that can tidy.
        """
        for table, columns in self._ADDED_COLUMNS.items():
            async with self.conn.execute(f"PRAGMA table_info({table})") as cursor:
                existing = {row[1] for row in await cursor.fetchall()}
            if not existing:  # table itself is absent -- create_database just made it
                continue
            for name, declaration in columns.items():
                if name in existing:
                    continue
                self.logger.info("migrating %s: adding column %s", table, name)
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                if (table, name) == ("experiment", "pyrometer_emissivity"):
                    await self._backfill_emissivity()
        await self.conn.commit()
        await self._migrate_experiments_to_growths()

    async def _backfill_emissivity(self) -> None:
        """Growths recorded before the column existed get the emissivity the
        pyrometer ran at then (lumi.experiment.pyrometer): their temperatures mean
        nothing without it. Only on the migration that adds the column, so a value
        corrected by hand afterwards stays."""
        async with self.conn.execute("SELECT experiment_id FROM experiment") as cursor:
            ids = [row[0] for row in await cursor.fetchall()]
        await self.conn.executemany(
            "UPDATE experiment SET pyrometer_emissivity = ? WHERE experiment_id = ?",
            [(emissivity_for_experiment(i), i) for i in ids])
        self.logger.info("migrating experiment: filled pyrometer_emissivity for %d growths", len(ids))

    async def _migration_done(self, name: str) -> bool:
        async with self.conn.execute("SELECT 1 FROM schema_migration WHERE name = ?", (name,)) as cursor:
            return await cursor.fetchone() is not None

    async def _mark_migration(self, name: str, detail: dict) -> None:
        await self.conn.execute(
            "INSERT OR REPLACE INTO schema_migration (name, done_at, detail) VALUES (?, ?, ?)",
            (name, time.time(), json.dumps(detail)))
        await self.conn.commit()

    def backup_path(self, label: str) -> Path:
        """Where a copy of the database goes before a migration rewrites what it means:
        beside it, named for the migration and the time."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = Path(self.db_path)
        return path.with_name(f"{path.stem}.before-{label}-{stamp}{path.suffix}")

    async def _migrate_experiments_to_growths(self) -> None:
        """Rebuild the growth record from the `experiment` rows, once.

        Each experiment row becomes one layer, keeping its id as legacy_experiment_id
        (the pyrometer's emissivity rule and old measurements key on it). Rows sharing
        a sequence_run_id are one growth, in id order. The other rows are grouped by
        sample, as the live recorder does (GrowthRecorder): consecutive rows (id order)
        on the same sample, each written within IDLE_CLOSE_S of the one before, with no
        finish_current_pixel / finish_substrate step between them and the same retired
        state, are one growth -- the lab recorded one recording per layer, so a bilayer
        was two rows. A layer's
        time is its journal step's where one links to it (a sequence_layer step names
        its experiment_id), else when the row was written. Pre-ablation becomes a
        train with no time; the rest of the trains were never recorded. Records and
        measurements gain the growth they belong to.

        Additive: the experiment and record tables are left as they are, and the
        database is copied aside first (VACUUM INTO) when there is anything to move.
        Runs once (schema_migration), so experiment rows written after it -- they
        still are, beside the growth record, until the Deck has moved over -- are
        linked by the live path instead (GrowthRecorder.link_experiment).
        """
        name = "experiments_to_growths"
        if await self._migration_done(name):
            return
        async with self.conn.execute("SELECT * FROM experiment ORDER BY experiment_id") as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]
        if not rows:
            await self._mark_migration(name, {"growths": 0, "layers": 0})
            return
        if self.db_path != ":memory:":
            backup = self.backup_path("growths")
            await self.conn.execute("VACUUM INTO ?", (str(backup),))
            self.logger.info("migrating to growths: a copy of the database is at %s", backup)

        async with self.conn.execute(
            "SELECT step_id, started_at, ended_at, sample_id, params, result FROM step "
            "WHERE kind = 'sequence_layer' AND result IS NOT NULL"
        ) as cursor:
            steps = {}
            for r in await cursor.fetchall():
                try:
                    eid = json.loads(r["result"] or "{}").get("experiment_id")
                except (TypeError, ValueError):
                    eid = None
                if eid is not None:
                    steps[int(eid)] = dict(r)

        from lumi.experiment.growth import IDLE_CLOSE_S  # here: growth.py is the live side

        async with self.conn.execute(
            "SELECT started_at FROM step WHERE kind IN ('finish_current_pixel', 'finish_substrate')"
        ) as cursor:
            finishes = sorted(to_epoch(r[0]) or 0.0 for r in await cursor.fetchall())

        def at(row: dict) -> float | None:
            step = steps.get(row["experiment_id"])
            return step["started_at"] if step else to_epoch(row.get("experiment_created_at"))

        groups: list[list[dict]] = []
        by_run: dict[str, list[dict]] = {}
        last: tuple[list[dict], int | None, float | None, str] | None = None  # the open by-sample group
        for row in rows:
            run = row.get("sequence_run_id")
            if run:
                if run not in by_run:
                    by_run[run] = []
                    groups.append(by_run[run])
                by_run[run].append(row)
                last = None
                continue
            sample_id, t = await self._legacy_sample_id(row), at(row)
            retired = "retired" if row.get("state") == "retired" else "active"
            if (last is not None and sample_id is not None and last[1] == sample_id and last[3] == retired
                    and t is not None and last[2] is not None and 0 <= t - last[2] <= IDLE_CLOSE_S
                    and not any(last[2] < f < t for f in finishes)):
                last[0].append(row)
                last = (last[0], sample_id, t, retired)
            else:
                groups.append([row])
                last = (groups[-1], sample_id, t, retired)

        n_layers = 0
        growth_of: dict[int, tuple[int, int]] = {}
        for group in groups:
            first = group[0]
            sample_id = await self._legacy_sample_id(first)
            times = []
            for row in group:
                step = steps.get(row["experiment_id"])
                times.append(step["started_at"] if step else to_epoch(row.get("experiment_created_at")))
            started = next((t for t in times if t is not None), None) or 0.0
            ended = max((t for t in times if t is not None), default=None)
            request = {k: first.get(k) for k in (
                "do_preablation", "preablation_pulse", "preablation_frequency",
                "before_experiment_waittime", "after_experiment_waittime", "ramp_rate")
                if first.get(k) not in (None, 0, False)}
            request["migrated_from"] = [r["experiment_id"] for r in group]
            cursor = await self.conn.execute(
                """INSERT INTO growth (growth_uuid, kind, sample_id, substrate_id, pixel_index,
                   project_id, sequence_name, sequence_version, sequence_hash, run_id, request,
                   started_at, ended_at, outcome, message, pyrometer_emissivity,
                   laser_meter_ratio, laser_source_mj, laser_meter_mj, state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'migrated', ?, ?, ?, ?, ?, ?)""",
                (first.get("experiment_uuid") or str(uuid4()),
                 "sequence" if first.get("sequence_run_id") else "deposition",
                 sample_id, first.get("substrate_id"),
                 first.get("pixel_location") if first.get("is_pixel") else None,
                 first.get("project_id"), first.get("sequence_name"), first.get("sequence_version"),
                 first.get("sequence_hash"), first.get("sequence_run_id"), json.dumps(request),
                 started, ended, "rebuilt from experiment rows; trains were not recorded then",
                 first.get("pyrometer_emissivity"), first.get("laser_meter_ratio"),
                 first.get("laser_source_energy"), first.get("laser_power"),
                 "retired" if all(r.get("state") == "retired" for r in group) else "active"))
            growth_id = cursor.lastrowid
            for seq, (row, at) in enumerate(zip(group, times)):
                step = steps.get(row["experiment_id"])
                if row.get("do_preablation") and row.get("preablation_pulse"):
                    await self.conn.execute(
                        """INSERT INTO growth_train (growth_id, seq, kind, material, pulses_requested,
                           pulses_fired, rate_hz, shutter_away)
                           VALUES (?, (SELECT COUNT(*) FROM growth_train WHERE growth_id = ?),
                                   'preablation', ?, ?, ?, ?, 0)""",
                        (growth_id, growth_id, row.get("target_material"), row["preablation_pulse"],
                         row["preablation_pulse"], row.get("preablation_frequency")))
                cursor = await self.conn.execute(
                    """INSERT INTO growth_layer (growth_id, seq, step_id, legacy_experiment_id,
                       material, num_pulse, rate_hz, meter_mj, source_mj, started_at, ended_at,
                       temperature, pressure, temperature_min, temperature_max, pressure_min, pressure_max)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (growth_id, seq, step["step_id"] if step else None, row["experiment_id"],
                     row.get("target_material"), row.get("num_pulse") or 0, row.get("laser_pulse_rate"),
                     row.get("laser_power"), row.get("laser_source_energy"), at,
                     step.get("ended_at") if step else None,
                     row.get("temperature"), row.get("pressure"), row.get("temperature"),
                     row.get("temperature"), row.get("pressure"), row.get("pressure")))
                growth_of[row["experiment_id"]] = (growth_id, cursor.lastrowid)
                n_layers += 1

        async with self.conn.execute(
            "SELECT experiment_id, record_name, record_uuid, record_created_at FROM record "
            "WHERE experiment_id IS NOT NULL AND COALESCE(state, 'active') != 'retired'"
        ) as cursor:
            records = await cursor.fetchall()
        for r in records:
            link = growth_of.get(r["experiment_id"])
            if link and r["record_name"]:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO growth_recording (growth_id, record_name, record_uuid, added_at) "
                    "VALUES (?, ?, ?, ?)",
                    (link[0], r["record_name"], r["record_uuid"], to_epoch(r["record_created_at"]) or 0.0))
        await self.conn.executemany(
            "UPDATE measurement SET growth_id = ?, layer_id = ? WHERE experiment_id = ? AND growth_id IS NULL",
            [(g, layer, e) for e, (g, layer) in growth_of.items()])
        await self.conn.commit()
        detail = {"growths": len(groups), "layers": n_layers, "records": len(records)}
        await self._mark_migration(name, detail)
        self.logger.info("migrated %d experiment rows to %d growths", n_layers, len(groups))

    async def _legacy_sample_id(self, row: dict) -> int | None:
        """The sample an experiment row grew on: its position's, else the substrate's
        whole-substrate sample, else the substrate's root."""
        substrate_id = row.get("substrate_id")
        if substrate_id is None:
            return None
        index = row.get("pixel_location") if row.get("is_pixel") else 0
        for sql, args in (
            ("SELECT sample_id FROM sample WHERE substrate_id = ? AND pixel_index = ? AND kind = 'position'",
             (substrate_id, index)),
            ("SELECT sample_id FROM sample WHERE substrate_id = ? AND pixel_index IS NULL AND kind = 'position'",
             (substrate_id,)),
            ("SELECT sample_id FROM sample WHERE substrate_id = ? AND kind = 'substrate'", (substrate_id,)),
        ):
            async with self.conn.execute(sql, args) as cursor:
                found = await cursor.fetchone()
            if found:
                return found[0]
        return None

    # --- generic CRUD ----------------------------------------------------------
    # One filtered/paged reader, one updater and one soft-remover, shared by every
    # entity a data-management client browses. The alternative -- a hand-written
    # query per table -- is how `ListSteps` ended up with a limit while ListSamples
    # and ListMeasurements had none and nothing had a time window.

    #: table -> (primary key, creation-time column, columns a text `search` scans).
    _TABLES: dict[str, tuple[str, str, tuple[str, ...]]] = {
        "substrate": ("substrate_id", "substrate_created_at",
                      ("substrate_name", "materials", "orientation", "substrate_uuid")),
        "project": ("project_id", "project_created_at", ("project_name", "description")),
        "experiment": ("experiment_id", "experiment_created_at",
                       ("target_material", "experiment_uuid")),
        "record": ("record_id", "record_created_at", ("record_name", "record_uuid")),
        "sample": ("sample_id", "created_at", ("sample_name", "notes", "sample_uuid")),
        "measurement": ("measurement_id", "created_at", ("kind", "source")),
        "step": ("step_id", "started_at", ("kind", "actor", "source")),
        "growth": ("growth_id", "started_at", ("kind", "sequence_name", "notes", "run_id", "growth_uuid")),
        "maintenance_event": ("maintenance_id", "occurred_at",
                              ("equipment", "kind", "title", "notes", "actor")),
    }

    #: Whose creation-time column holds epoch floats rather than CURRENT_TIMESTAMP
    #: text. `step` alone: the journal passes time.time() straight through.
    _EPOCH_TIME_TABLES = frozenset({"step", "growth", "maintenance_event"})

    #: Whose rows carry the 'active'/'retired' soft-delete column. `sample.state` is
    #: deliberately not one of these -- it means planned/active/grown, a growth state,
    #: and overloading it with 'retired' would make "which positions are left" lie.
    _RETIRABLE = frozenset({"substrate", "project", "experiment", "record", "measurement", "growth",
                            "maintenance_event"})

    #: What `update_row` will write, per table. Identity columns (the primary key, the
    #: uuid) are absent on purpose: a correction fixes what a record says, it does not
    #: turn the record into a different one.
    _EDITABLE: dict[str, frozenset[str]] = {
        "substrate": frozenset({
            "materials", "orientation", "height", "width", "thickness", "pixel_spacing",
            "positions", "manufacture", "manufacture_date", "substrate_name", "state",
        }),
        "project": frozenset({"project_name", "description", "state"}),
        "experiment": frozenset({
            "project_id", "temperature", "pressure", "laser_power", "laser_pulse_rate",
            "target_material", "num_pulse", "do_preablation", "preablation_pulse",
            "preablation_frequency", "before_experiment_waittime",
            "after_experiment_waittime", "ramp_rate", "state", "pyrometer_emissivity",
        }),
        "record": frozenset({"record_name", "experiment_id", "state"}),
        "sample": frozenset({"sample_name", "notes", "state", "position_mm"}),
        "measurement": frozenset({"kind", "value", "detail", "series", "source", "state",
                                  "growth_id", "layer_id"}),
        # What happened in a growth is the recorder's; a person corrects what it is
        # filed under and adds notes.
        "growth": frozenset({"project_id", "notes", "state", "pyrometer_emissivity"}),
        # The equipment and kind are what the entry is; correcting those means retiring
        # it and logging the right one. When it happened can be fixed (a back-fill).
        "maintenance_event": frozenset({"title", "notes", "detail", "occurred_at", "state"}),
    }

    def _check_table(self, table: str, *, editable: bool = False) -> tuple[str, str, tuple[str, ...]]:
        if table not in self._TABLES:
            raise ValueError(f"not a listable table: {table!r} (have {sorted(self._TABLES)})")
        if editable and table not in self._EDITABLE:
            # `step` is the journal: append-only by design, so that what happened
            # cannot be quietly rewritten after the fact.
            raise ValueError(f"{table} rows are not editable")
        return self._TABLES[table]

    def _filter_sql(
        self, table: str, *, filters: dict | None, since: float | None, until: float | None,
        search: str | None, include_retired: bool,
    ) -> tuple[str, list]:
        _, time_column, search_columns = self._TABLES[table]
        where: list[str] = []
        args: list = []

        for column, value in (filters or {}).items():
            if value is None:
                continue
            where.append(f"{column} = ?")
            args.append(value)

        if not include_retired and table in self._RETIRABLE:
            # COALESCE, not `state = 'active'`: a row written before the column existed
            # reads back NULL and is still a perfectly good record.
            where.append("COALESCE(state, 'active') != 'retired'")

        # A wire-side window is always epoch; convert it once to whatever this table
        # stores rather than converting every row on the way out.
        as_stored = (lambda v: float(v)) if table in self._EPOCH_TIME_TABLES else from_epoch
        if since is not None:
            where.append(f"{time_column} >= ?")
            args.append(as_stored(since))
        if until is not None:
            where.append(f"{time_column} <= ?")
            args.append(as_stored(until))

        if search and search_columns:
            where.append("(" + " OR ".join(f"{c} LIKE ?" for c in search_columns) + ")")
            args.extend([f"%{search}%"] * len(search_columns))

        return (" WHERE " + " AND ".join(where) if where else ""), args

    async def list_rows(
        self,
        table: str,
        *,
        filters: dict | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "desc",
        search: str | None = None,
        include_retired: bool = False,
    ):
        """A filtered, paged read of one table. `since`/`until` are epoch seconds."""
        id_column, time_column, _ = self._check_table(table)
        clause, args = self._filter_sql(
            table, filters=filters, since=since, until=until, search=search,
            include_retired=include_retired,
        )
        direction = "DESC" if str(order).lower() != "asc" else "ASC"
        # Tie-break on the primary key so a page boundary is stable: CURRENT_TIMESTAMP
        # is second-resolution and two substrates registered in the same second would
        # otherwise be free to swap places between one page and the next. Rows
        # predating the timestamp column sort NULL, which SQLite puts last under DESC
        # -- the far end of a newest-first listing, which is where they belong.
        sql = (f"SELECT * FROM {table}{clause} "
               f"ORDER BY {time_column} {direction}, {id_column} {direction} LIMIT ? OFFSET ?")
        args.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
        async with self.conn.execute(sql, tuple(args)) as cursor:
            return await cursor.fetchall()

    async def count_rows(
        self,
        table: str,
        *,
        filters: dict | None = None,
        since: float | None = None,
        until: float | None = None,
        search: str | None = None,
        include_retired: bool = False,
    ) -> int:
        """How many rows the same filters match, ignoring limit/offset -- a pager
        needs the total, and asking for it by fetching everything defeats the point."""
        self._check_table(table)
        clause, args = self._filter_sql(
            table, filters=filters, since=since, until=until, search=search,
            include_retired=include_retired,
        )
        async with self.conn.execute(f"SELECT COUNT(*) FROM {table}{clause}", tuple(args)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else 0

    async def get_row(self, table: str, row_id: int):
        id_column, _, _ = self._check_table(table)
        async with self.conn.execute(
            f"SELECT * FROM {table} WHERE {id_column} = ?", (row_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def update_row(self, table: str, row_id: int, **fields) -> None:
        """Write the given columns of one row. An unknown column raises rather than
        being dropped: a typo'd field name that silently no-ops looks exactly like a
        correction that was applied."""
        id_column, _, _ = self._check_table(table, editable=True)
        unknown = set(fields) - self._EDITABLE[table]
        if unknown:
            raise ValueError(
                f"not editable on {table}: {sorted(unknown)} "
                f"(editable: {sorted(self._EDITABLE[table])})"
            )
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        await self.conn.execute(
            f"UPDATE {table} SET {assignments} WHERE {id_column} = ?",
            (*fields.values(), row_id),
        )
        await self.conn.commit()

    async def set_row_state(self, table: str, row_id: int, state: str) -> None:
        """Retire or restore a row. The remover, for every entity that has one.

        Nothing here deletes. growth.db is the record of every growth ever run on this
        chamber with no restore path, and a DELETE would orphan the steps, samples and
        measurements pointing at the row. Retiring hides it from listings and leaves
        the history readable.
        """
        if table not in self._RETIRABLE:
            raise ValueError(f"{table} rows cannot be retired (no state column)")
        await self.update_row(table, row_id, state=state)

    # --- project -------------------------------------------------------------

    async def add_project(self, project_name: str, description: str | None = None) -> int:
        """Add a new project and return its ID. Idempotent on project_name."""
        async with self.conn.execute(
            "SELECT project_id FROM project WHERE project_name = ?", (project_name,)
        ) as cursor:
            existing = await cursor.fetchone()
        if existing:
            return existing[0]

        async with self.conn.execute(
            "INSERT INTO project (project_name, description) VALUES (?, ?)",
            (project_name, description),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def modify_project(self, project_id: int, project_name: str, description: str) -> None:
        await self.conn.execute(
            "UPDATE project SET project_name = ?, description = ? WHERE project_id = ?",
            (project_name, description, project_id),
        )
        await self.conn.commit()

    async def remove_project(self, project_id: int) -> None:
        await self.conn.execute("DELETE FROM project WHERE project_id = ?", (project_id,))
        await self.conn.commit()

    async def get_project(self, project_id: int):
        async with self.conn.execute(
            "SELECT * FROM project WHERE project_id = ?", (project_id,)
        ) as cursor:
            project_info = await cursor.fetchone()

        async with self.conn.execute(
            """SELECT experiment.*, substrate.materials, substrate.orientation
            FROM experiment
            JOIN substrate ON experiment.substrate_id = substrate.substrate_id
            WHERE experiment.project_id = ?""",
            (project_id,),
        ) as cursor:
            experiments = await cursor.fetchall()

        return project_info, experiments

    async def get_projects(self):
        async with self.conn.execute("SELECT * FROM project") as cursor:
            return await cursor.fetchall()

    # --- substrate -------------------------------------------------------------

    async def add_substrate(
        self,
        materials: str,
        orientation: str,
        width: float,
        height: float,
        thickness: float,
        pixel_spacing: float,
        positions: str | None = None,
        substrate_uuid: str | None = None,
        manufacture: str | None = None,
        manufacture_date: str | None = None,
        substrate_name: str | None = None,
        created_at: str | None = None,
    ) -> int:
        substrate_uuid = substrate_uuid or str(uuid4())
        async with self.conn.execute(
            """INSERT INTO substrate
            (materials, orientation, width, height, thickness, pixel_spacing,
             positions, substrate_uuid, manufacture, manufacture_date, substrate_name,
             substrate_created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (materials, orientation, width, height, thickness, pixel_spacing,
             positions, substrate_uuid, manufacture, manufacture_date, substrate_name,
             created_at or utc_now()),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def update_substrate(self, substrate_id: int, **fields) -> None:
        return await self.update_row("substrate", substrate_id, **fields)

    async def get_substrates(self, include_retired: bool = False, **query):
        """Registered substrates, oldest first by default so the historical callers
        that indexed into this list are unaffected. `query` takes the same
        limit/offset/since/until/order/search `list_rows` does."""
        query.setdefault("order", "asc")
        query.setdefault("limit", 1000)
        return await self.list_rows("substrate", include_retired=include_retired, **query)

    async def count_substrate_experiments(self, substrate_id: int) -> int:
        """How many growths were run on a substrate. The gate on editing geometry:
        `width`/`pixel_spacing` renumber the positions, and a pixel index that already
        has an experiment row pointing at it cannot be renumbered without lying about
        where that growth happened."""
        async with self.conn.execute(
            "SELECT COUNT(*) FROM experiment WHERE substrate_id = ?", (substrate_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else 0

    async def delete_position_samples(self, substrate_id: int) -> int:
        """Drop a substrate's per-position sample rows, keeping the root.

        Only called from the geometry-edit path, which has already established that no
        experiment row references this substrate -- so these rows are the empty
        placeholders `_materialise_samples` created at registration and nothing points
        at them. The root row carries the substrate's uuid and stays.
        """
        async with self.conn.execute(
            "DELETE FROM sample WHERE substrate_id = ? AND kind != 'substrate'",
            (substrate_id,),
        ) as cursor:
            await self.conn.commit()
            return cursor.rowcount

    async def get_substrate(self, substrate_id: int):
        async with self.conn.execute(
            "SELECT * FROM substrate WHERE substrate_id = ?", (substrate_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def get_substrate_by_name(self, name: str):
        async with self.conn.execute(
            "SELECT * FROM substrate WHERE substrate_name = ?", (name,)
        ) as cursor:
            return await cursor.fetchone()

    # --- experiment / recording --------------------------------------------------

    async def add_experiment(
        self,
        substrate_id: int,
        is_pixel: bool = False,
        pixel_location: int | None = None,
        experiment_uuid: str | None = None,
        project_id: int | None = None,
        temperature: float | None = None,
        pressure: float | None = None,
        laser_power: float | None = None,
        laser_pulse_rate: float | None = None,
        target_material: str | None = None,
        num_pulse: int | None = None,
        pyrometer_emissivity: float | None = None,
        laser_source_energy: float | None = None,
        laser_meter_ratio: float | None = None,
        sequence: dict | None = None,
        do_preablation: bool = False,
        preablation_pulse: int | None = None,
        preablation_frequency: int | None = None,
    ) -> int:
        """`sequence`, for a layer a sequence grew: {name, version, content_hash, run_id}."""
        seq = sequence or {}
        async with self.conn.execute(
            """INSERT INTO experiment
            (substrate_id, is_pixel, pixel_location, experiment_uuid, project_id,
             temperature, pressure, laser_power, laser_pulse_rate, target_material, num_pulse,
             pyrometer_emissivity, laser_source_energy, laser_meter_ratio,
             sequence_name, sequence_version, sequence_hash, sequence_run_id,
             do_preablation, preablation_pulse, preablation_frequency)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (substrate_id, is_pixel, pixel_location, experiment_uuid, project_id,
             temperature, pressure, laser_power, laser_pulse_rate, target_material, num_pulse,
             pyrometer_emissivity, laser_source_energy, laser_meter_ratio,
             seq.get("name"), seq.get("version"), seq.get("content_hash"), seq.get("run_id"),
             do_preablation, preablation_pulse, preablation_frequency),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def get_used_pixel_indices(self, substrate_id: int) -> set[int]:
        """Which of a substrate's positions have already been grown on.

        `resume_substrate` used to rebuild a Substrate with `current_position_id = 0`
        and an empty accessed set, so resuming a campaign after a node restart handed
        back a spent pixel and deposited on top of it. The history was always here --
        one `experiment` row per growth -- it was just never read back.

        A single-deposition growth (`is_pixel = 0`) writes a NULL `pixel_location` but
        still consumes position 0, which is what `finish_substrate` advances past; it
        counts as used.

        A retired experiment does not count. Retiring a growth that was recorded by
        mistake is the one way to hand its position back -- `reopen_position` only
        undoes the bookkeeping, and would be overruled here on the next resume if the
        experiment row still stood.
        """
        async with self.conn.execute(
            "SELECT is_pixel, pixel_location FROM experiment "
            "WHERE substrate_id = ? AND COALESCE(state, 'active') != 'retired'",
            (substrate_id,),
        ) as cursor:
            rows = await cursor.fetchall()

        used: set[int] = set()
        for is_pixel, pixel_location in rows:
            if is_pixel and pixel_location is not None:
                used.add(int(pixel_location))
            elif not is_pixel:
                used.add(0)
        # A growth with a layer grew on its position, whether or not an experiment row
        # was written for it too.
        async with self.conn.execute(
            "SELECT DISTINCT COALESCE(g.pixel_index, 0) FROM growth g "
            "WHERE g.substrate_id = ? AND COALESCE(g.state, 'active') != 'retired' AND g.no_sample = 0 "
            "AND g.outcome != 'migrated' AND EXISTS (SELECT 1 FROM growth_layer l WHERE l.growth_id = g.growth_id)",
            (substrate_id,),
        ) as cursor:
            used.update(int(r[0]) for r in await cursor.fetchall())
        return used

    async def add_recording(self, experiment_id: int | None, record_name: str, record_uuid: str) -> int:
        async with self.conn.execute(
            "INSERT INTO record (experiment_id, record_name, record_uuid, record_created_at)"
            " VALUES (?, ?, ?, ?)",
            (experiment_id, record_name, record_uuid, utc_now()),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def get_experiment(self, experiment_id: int):
        async with self.conn.execute(
            """SELECT experiment.*, substrate.materials, substrate.orientation,
                   record.record_id, record.record_name
            FROM experiment
            JOIN substrate ON experiment.substrate_id = substrate.substrate_id
            LEFT JOIN record ON experiment.experiment_id = record.experiment_id
            WHERE experiment.experiment_id = ?""",
            (experiment_id,),
        ) as cursor:
            return await cursor.fetchone()

    async def get_experiment_by_uuid(self, experiment_uuid: str):
        async with self.conn.execute(
            """SELECT experiment.*, substrate.materials, substrate.orientation,
                   record.record_id, record.record_name
            FROM experiment
            JOIN substrate ON experiment.substrate_id = substrate.substrate_id
            LEFT JOIN record ON experiment.experiment_id = record.experiment_id
            WHERE experiment.experiment_uuid = ?""",
            (experiment_uuid,),
        ) as cursor:
            return await cursor.fetchone()

    async def get_experiments(self):
        async with self.conn.execute("SELECT * FROM experiment") as cursor:
            return await cursor.fetchall()

    async def get_substrate_experiments(self, substrate_id: int):
        async with self.conn.execute(
            """SELECT experiment.*, substrate.materials, substrate.orientation,
                   record.record_id, record.record_name
            FROM experiment
            JOIN substrate ON experiment.substrate_id = substrate.substrate_id
            LEFT JOIN record ON experiment.experiment_id = record.experiment_id
            WHERE substrate.substrate_id = ?""",
            (substrate_id,),
        ) as cursor:
            return await cursor.fetchall()

    async def get_pixel_experiments(self):
        async with self.conn.execute(
            """SELECT experiment.*, substrate.materials, substrate.orientation,
                   record.record_id, record.record_name
            FROM experiment
            JOIN substrate ON experiment.substrate_id = substrate.substrate_id
            LEFT JOIN record ON experiment.experiment_id = record.experiment_id
            WHERE experiment.is_pixel = TRUE"""
        ) as cursor:
            return await cursor.fetchall()

    async def get_records(self):
        async with self.conn.execute("SELECT * FROM record") as cursor:
            return await cursor.fetchall()

    # --- schema introspection / migration helpers --------------------------------

    # --- sample: what exists ---------------------------------------------------

    async def add_sample(
        self,
        substrate_id: int,
        *,
        kind: str = "position",
        pixel_index: int | None = None,
        position_mm: float | None = None,
        sample_name: str | None = None,
        parent_sample_id: int | None = None,
        state: str = "planned",
        sample_uuid: str | None = None,
        notes: str | None = None,
    ) -> int:
        async with self.conn.execute(
            """INSERT INTO sample
            (sample_uuid, parent_sample_id, substrate_id, kind, pixel_index,
             position_mm, sample_name, state, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sample_uuid or str(uuid4()), parent_sample_id, substrate_id, kind,
             pixel_index, position_mm, sample_name, state, notes),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def get_sample(self, sample_id: int):
        async with self.conn.execute(
            "SELECT * FROM sample WHERE sample_id = ?", (sample_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def get_samples_for_substrate(self, substrate_id: int):
        async with self.conn.execute(
            "SELECT * FROM sample WHERE substrate_id = ? ORDER BY pixel_index IS NULL, pixel_index",
            (substrate_id,),
        ) as cursor:
            return await cursor.fetchall()

    async def find_sample(self, substrate_id: int, pixel_index: int | None):
        """The sample row for one growth position. `pixel_index=None` is the
        whole-substrate (single-deposition) sample, so `IS NULL` rather than `= ?`."""
        if pixel_index is None:
            sql = "SELECT * FROM sample WHERE substrate_id = ? AND pixel_index IS NULL"
            args: tuple = (substrate_id,)
        else:
            sql = "SELECT * FROM sample WHERE substrate_id = ? AND pixel_index = ?"
            args = (substrate_id, pixel_index)
        async with self.conn.execute(sql, args) as cursor:
            return await cursor.fetchone()

    async def mark_sample_active(self, substrate_id: int, pixel_index: int) -> None:
        """A position's sample is being grown on: "planned" becomes "active". One that
        is already active or grown keeps its state."""
        await self.conn.execute(
            "UPDATE sample SET state = 'active' WHERE substrate_id = ? AND pixel_index = ? "
            "AND kind = 'position' AND state = 'planned'", (substrate_id, pixel_index)
        )
        await self.conn.commit()

    async def set_sample_state(self, sample_id: int, state: str) -> None:
        await self.conn.execute(
            "UPDATE sample SET state = ? WHERE sample_id = ?", (state, sample_id)
        )
        await self.conn.commit()

    async def get_layer_stack(self, sample_id: int):
        """The stack on a sample, bottom-up: (seq, material, num_pulse, step_id, at,
        is_dryrun).

        Deliberately a query and not a `layer` table. A stored stack is a second copy
        of something the journal already knows, and the two drift the first time a
        growth fails halfway -- here a layer exists exactly when a deposition step
        succeeded on this sample.

        Dryrun layers are included, not dropped: a dryrun deposits nothing onto the
        physical sample, but it is still a step someone ran and needs to see -- a
        rehearsed recipe silently vanishing from the stack looked like the run itself
        had gone missing. Each layer carries `is_dryrun` so a caller can grey those out
        instead of pretending they never happened.
        """
        async with self.conn.execute(
            """SELECT json_extract(params, '$.target_material'),
                      json_extract(params, '$.num_pulse'),
                      step_id, started_at,
                      COALESCE(json_extract(params, '$.is_dryrun'), 0)
               FROM step
               WHERE sample_id = ? AND kind IN ('perform_deposition', 'sequence_layer') AND ok = 1
               ORDER BY started_at""",
            (sample_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        links = await self.layers_for_steps([r[2] for r in rows])
        return [
            {"seq": i, "material": m, "num_pulse": n, "step_id": sid, "started_at": at,
             "is_dryrun": bool(dry), **links.get(sid, {})}
            for i, (m, n, sid, at, dry) in enumerate(rows)
        ]

    # --- calibration: what the driver has learned about the chamber --------------

    async def get_calibration(self, name: str) -> float | None:
        async with self.conn.execute("SELECT value FROM calibration WHERE name = ?", (name,)) as cursor:
            row = await cursor.fetchone()
        return None if row is None else float(row["value"])

    async def set_calibration(self, name: str, value: float, source: str | None = None) -> None:
        await self.conn.execute(
            """INSERT INTO calibration (name, value, source) VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                value = excluded.value, source = excluded.source, set_at = CURRENT_TIMESTAMP""",
            (name, value, source),
        )
        await self.conn.commit()

    # --- the daily laser test --------------------------------------------------

    async def add_laser_test(self, *, tested_at: float, hv_kv: float, pulses: int | None,
                             rate_hz: float | None, fired_by: str, source_mj: float,
                             meter_mj: float, actor: str | None = None) -> dict:
        async with self.conn.execute(
            """INSERT INTO laser_test (tested_at, hv_kv, pulses, rate_hz, fired_by, source_mj,
            meter_mj, ratio, actor) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (tested_at, hv_kv, pulses, rate_hz, fired_by, source_mj, meter_mj,
             meter_mj / source_mj, actor),
        ) as cursor:
            test_id = cursor.lastrowid
        await self.conn.commit()
        return await self.get_laser_test(test_id)

    async def get_laser_test(self, test_id: int) -> dict | None:
        async with self.conn.execute("SELECT * FROM laser_test WHERE test_id = ?", (test_id,)) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_laser_tests(self, limit: int = 30) -> list[dict]:
        async with self.conn.execute(
            "SELECT * FROM laser_test ORDER BY tested_at DESC, test_id DESC LIMIT ?", (limit,)
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    # --- per-target pre-ablation --------------------------------------------------

    async def get_target_preablation(self, target_material: str) -> dict | None:
        async with self.conn.execute(
            "SELECT * FROM target_preablation WHERE target_material = ?", (target_material,)
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_target_preablation(self) -> list[dict]:
        async with self.conn.execute(
            "SELECT * FROM target_preablation ORDER BY target_material") as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def set_target_preablation(self, target_material: str, num_pulse: int, frequency: float,
                                     set_by: str | None = None) -> dict:
        await self.conn.execute(
            """INSERT INTO target_preablation (target_material, num_pulse, frequency, set_by)
            VALUES (?, ?, ?, ?) ON CONFLICT(target_material) DO UPDATE SET
                num_pulse = excluded.num_pulse, frequency = excluded.frequency,
                set_by = excluded.set_by, set_at = CURRENT_TIMESTAMP""",
            (target_material, num_pulse, frequency, set_by),
        )
        await self.conn.commit()
        return await self.get_target_preablation(target_material)

    # --- sequences: step lists pld-service runs ----------------------------------

    async def save_sequence(self, name: str, steps_json: str, content_hash: str,
                            description: str | None = None, saved_by: str | None = None) -> dict:
        """The next version of `name`, or the latest one unchanged if its steps are
        the same (so re-saving does not undo an approval)."""
        latest = await self.get_sequence(name)
        if latest is not None and latest["content_hash"] == content_hash:
            return latest
        version = (latest["version"] + 1) if latest else 1
        await self.conn.execute(
            """INSERT INTO sequence (name, version, steps_json, content_hash, description,
            saved_by, saved_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (name, version, steps_json, content_hash, description, saved_by, time.time()),
        )
        await self.conn.commit()
        return await self.get_sequence(name, version)

    async def get_sequence(self, name: str, version: int | None = None) -> dict | None:
        """One version, or the latest when `version` is None."""
        if version is None:
            sql, args = "SELECT * FROM sequence WHERE name = ? ORDER BY version DESC LIMIT 1", (name,)
        else:
            sql, args = "SELECT * FROM sequence WHERE name = ? AND version = ?", (name, version)
        async with self.conn.execute(sql, args) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_sequences(self, name: str | None = None) -> list[dict]:
        """Every version, newest first by name; or every version of one name."""
        sql = "SELECT * FROM sequence"
        args: tuple = ()
        if name is not None:
            sql, args = sql + " WHERE name = ?", (name,)
        async with self.conn.execute(sql + " ORDER BY name, version DESC", args) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def approve_sequence(self, name: str, version: int, approved_by: str) -> dict | None:
        await self.conn.execute(
            """UPDATE sequence SET approved_by = ?, approved_at = ?
            WHERE name = ? AND version = ? AND approved_at IS NULL""",
            (approved_by, time.time(), name, version),
        )
        await self.conn.commit()
        return await self.get_sequence(name, version)

    # --- chamber session + step journal: what happened -------------------------

    async def start_chamber_session(self, node_instance: str | None = None) -> int:
        async with self.conn.execute(
            "INSERT INTO chamber_session (session_uuid, node_instance) VALUES (?, ?)",
            (str(uuid4()), node_instance),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def end_chamber_session(self, session_id: int) -> None:
        await self.conn.execute(
            "UPDATE chamber_session SET ended_at = CURRENT_TIMESTAMP WHERE session_id = ?",
            (session_id,),
        )
        await self.conn.commit()

    async def add_step(
        self,
        kind: str,
        *,
        step_uuid: str,
        started_at: float,
        session_id: int | None = None,
        parent_step_id: int | None = None,
        sample_id: int | None = None,
        params: str | None = None,
        actor: str | None = None,
        source: str | None = None,
    ) -> int:
        async with self.conn.execute(
            """INSERT INTO step
            (step_uuid, session_id, parent_step_id, sample_id, kind, params,
             actor, source, started_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (step_uuid, session_id, parent_step_id, sample_id, kind, params,
             actor, source, started_at),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def finish_step(
        self,
        step_id: int,
        *,
        ok: bool,
        ended_at: float,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        await self.conn.execute(
            "UPDATE step SET ok = ?, ended_at = ?, result = ?, error = ? WHERE step_id = ?",
            (ok, ended_at, result, error, step_id),
        )
        await self.conn.commit()

    async def get_steps(self, session_id: int | None = None, sample_id: int | None = None):
        where, args = [], []
        if session_id is not None:
            where.append("session_id = ?")
            args.append(session_id)
        if sample_id is not None:
            where.append("sample_id = ?")
            args.append(sample_id)
        sql = "SELECT * FROM step"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_at, step_id"
        async with self.conn.execute(sql, tuple(args)) as cursor:
            return await cursor.fetchall()

    # --- measurement: what it measured -----------------------------------------

    async def add_measurement(
        self,
        sample_id: int,
        kind: str,
        *,
        value: float | None = None,
        detail: str | None = None,
        source: str | None = None,
        step_id: int | None = None,
        experiment_id: int | None = None,
        record_id: int | None = None,
        series: str | None = None,
        growth_id: int | None = None,
        layer_id: int | None = None,
    ) -> int:
        async with self.conn.execute(
            """INSERT INTO measurement
            (sample_id, step_id, experiment_id, kind, value, detail, source, record_id, series,
             growth_id, layer_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sample_id, step_id, experiment_id, kind, value, detail, source, record_id, series,
             growth_id, layer_id),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    # --- measurement files: the index; the bytes are on disk ---------------------

    async def add_measurement_file(
        self, measurement_id: int, *, file_uuid: str, file_name: str, media_type: str,
        size_bytes: int, sha256: str, stored_path: str, role: str = "raw",
        description: str | None = None, meta: str | None = None,
    ) -> int:
        async with self.conn.execute(
            """INSERT INTO measurement_file
            (file_uuid, measurement_id, file_name, media_type, size_bytes, sha256,
             stored_path, role, description, meta)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_uuid, measurement_id, file_name, media_type, size_bytes, sha256,
             stored_path, role, description, meta),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def get_measurement_file(self, file_id: int):
        async with self.conn.execute(
            "SELECT * FROM measurement_file WHERE file_id = ?", (file_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def get_measurement_files(self, measurement_ids: list[int], include_retired: bool = False):
        """{measurement_id: [rows]}, in upload order."""
        out: dict[int, list] = {mid: [] for mid in measurement_ids}
        if not measurement_ids:
            return out
        marks = ",".join("?" * len(measurement_ids))
        sql = f"SELECT * FROM measurement_file WHERE measurement_id IN ({marks})"
        if not include_retired:
            sql += " AND state != 'retired'"
        async with self.conn.execute(sql + " ORDER BY file_id", tuple(measurement_ids)) as cursor:
            for row in await cursor.fetchall():
                out[row["measurement_id"]].append(row)
        return out

    async def set_measurement_file_state(self, file_id: int, state: str) -> None:
        await self.conn.execute(
            "UPDATE measurement_file SET state = ? WHERE file_id = ?", (state, file_id)
        )
        await self.conn.commit()

    # --- maintenance: the chamber's history of calibrations and repairs ------------

    async def add_maintenance(
        self, equipment: str, kind: str, *, occurred_at: float | None = None,
        title: str | None = None, notes: str | None = None, detail: str | None = None,
        actor: str | None = None,
    ) -> int:
        now = time.time()
        async with self.conn.execute(
            """INSERT INTO maintenance_event
            (maintenance_uuid, equipment, kind, occurred_at, title, notes, detail, actor, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid4()), equipment, kind, now if occurred_at is None else float(occurred_at),
             title, notes, detail, actor, now),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def maintenance_after(self, when: float | None = None):
        """Active maintenance entries done after `when` (epoch), oldest first; every
        active one when None."""
        sql = "SELECT * FROM maintenance_event WHERE COALESCE(state, 'active') != 'retired'"
        args: tuple = ()
        if when is not None:
            sql += " AND occurred_at > ?"
            args = (float(when),)
        async with self.conn.execute(sql + " ORDER BY occurred_at, maintenance_id", args) as cursor:
            return await cursor.fetchall()

    async def add_maintenance_file(
        self, maintenance_id: int, *, file_uuid: str, file_name: str, media_type: str,
        size_bytes: int, sha256: str, stored_path: str, role: str = "data",
        description: str | None = None, meta: str | None = None,
    ) -> int:
        async with self.conn.execute(
            """INSERT INTO maintenance_file
            (file_uuid, maintenance_id, file_name, media_type, size_bytes, sha256,
             stored_path, role, description, meta)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_uuid, maintenance_id, file_name, media_type, size_bytes, sha256,
             stored_path, role, description, meta),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def get_maintenance_file(self, file_id: int):
        async with self.conn.execute(
            "SELECT * FROM maintenance_file WHERE file_id = ?", (file_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def get_maintenance_files(self, maintenance_ids: list[int], include_retired: bool = False):
        """{maintenance_id: [rows]}, in upload order."""
        out: dict[int, list] = {mid: [] for mid in maintenance_ids}
        if not maintenance_ids:
            return out
        marks = ",".join("?" * len(maintenance_ids))
        sql = f"SELECT * FROM maintenance_file WHERE maintenance_id IN ({marks})"
        if not include_retired:
            sql += " AND state != 'retired'"
        async with self.conn.execute(sql + " ORDER BY file_id", tuple(maintenance_ids)) as cursor:
            for row in await cursor.fetchall():
                out[row["maintenance_id"]].append(row)
        return out

    async def set_maintenance_file_state(self, file_id: int, state: str) -> None:
        await self.conn.execute(
            "UPDATE maintenance_file SET state = ? WHERE file_id = ?", (state, file_id)
        )
        await self.conn.commit()

    # --- snapshots -----------------------------------------------------------------

    _SNAPSHOT_COLUMNS = (
        "snapshot_uuid", "session_id", "sample_id", "camera", "stage", "note", "width", "height",
        "dtype", "channels", "pixel_min", "pixel_max", "raw_path", "raw_bytes", "raw_sha256",
        "jpeg_path", "jpeg_bytes", "taken_at",
    )

    async def add_snapshot(self, **row) -> int:
        row.setdefault("taken_at", utc_now())
        columns = self._SNAPSHOT_COLUMNS
        async with self.conn.execute(
            f"INSERT INTO snapshot ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            tuple(row.get(c) for c in columns),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def get_snapshot(self, snapshot_id: int):
        async with self.conn.execute(
            "SELECT * FROM snapshot WHERE snapshot_id = ?", (snapshot_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def list_snapshots(
        self, *, sample_id: int | None = None, session_id: int | None = None,
        camera: str | None = None, stage: str | None = None,
        include_retired: bool = False, limit: int = 100,
    ):
        where, args = [], []
        for column, value in (("sample_id", sample_id), ("session_id", session_id),
                              ("camera", camera), ("stage", stage)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        if not include_retired:
            where.append("state != 'retired'")
        sql = "SELECT * FROM snapshot"
        if where:
            sql += " WHERE " + " AND ".join(where)
        async with self.conn.execute(sql + " ORDER BY snapshot_id LIMIT ?", (*args, limit)) as cursor:
            return await cursor.fetchall()

    async def set_snapshot_state(self, snapshot_id: int, state: str) -> None:
        await self.conn.execute(
            "UPDATE snapshot SET state = ? WHERE snapshot_id = ?", (state, snapshot_id)
        )
        await self.conn.commit()

    async def get_measurements(self, sample_id: int, kind: str | None = None):
        if kind is None:
            sql, args = "SELECT * FROM measurement WHERE sample_id = ?", (sample_id,)
        else:
            sql = "SELECT * FROM measurement WHERE sample_id = ? AND kind = ?"
            args = (sample_id, kind)
        async with self.conn.execute(sql + " ORDER BY created_at", args) as cursor:
            return await cursor.fetchall()

    async def query_measurements(
        self,
        *,
        sample_id: int | None = None,
        kind: str | None = None,
        substrate_id: int | None = None,
    ):
        where, args = [], []
        if sample_id is not None:
            where.append("m.sample_id = ?")
            args.append(sample_id)
        if kind is not None:
            where.append("m.kind = ?")
            args.append(kind)
        if substrate_id is not None:
            where.append("s.substrate_id = ?")
            args.append(substrate_id)
        sql = "SELECT m.* FROM measurement m JOIN sample s ON s.sample_id = m.sample_id"
        if where:
            sql += " WHERE " + " AND ".join(where)
        async with self.conn.execute(sql + " ORDER BY m.created_at", tuple(args)) as cursor:
            return await cursor.fetchall()

    async def growth_conditions(self, sample_id: int) -> dict:
        """The conditions that produced a sample, for a GP training set.

        Both sources are needed and neither is sufficient. The `experiment` row holds
        the *measured* values a GP is actually regressing on -- the pressure read off
        the gauge, the laser pulse energy read off the meter -- which the deposition request
        never carried. The journal step holds what was asked of the hardware, plus the
        material resolved at the time. So the row is the base and the step overlays it;
        a sample grown before the journal existed still gets the row alone.
        """
        conditions: dict = {}

        async with self.conn.execute(
            """SELECT e.temperature, e.pressure, e.laser_power, e.laser_pulse_rate,
                      e.target_material, e.num_pulse
               FROM experiment e
               JOIN sample s ON s.substrate_id = e.substrate_id
               WHERE s.sample_id = ?
                 AND (e.pixel_location IS s.pixel_index OR e.is_pixel = 0)
               ORDER BY e.experiment_created_at DESC LIMIT 1""",
            (sample_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None:
            keys = ("temperature", "pressure", "laser_power", "laser_repetition_rate",
                    "target_material", "num_pulse")
            conditions.update({k: v for k, v in zip(keys, row) if v is not None})

        async with self.conn.execute(
            """SELECT params FROM step
               WHERE sample_id = ? AND kind IN ('perform_deposition', 'sequence_layer') AND ok = 1
               ORDER BY started_at DESC LIMIT 1""",
            (sample_id,),
        ) as cursor:
            step_row = await cursor.fetchone()
        if step_row and step_row[0]:
            try:
                value = json.loads(step_row[0])
            except (TypeError, ValueError):
                value = None
            if isinstance(value, dict):
                conditions.update({k: v for k, v in value.items() if v is not None})

        return conditions

    # --- growth: what was grown, as it happened ------------------------------------

    _GROWTH_COLUMNS = frozenset({
        "kind", "sample_id", "substrate_id", "pixel_index", "project_id", "sequence_id",
        "sequence_name", "sequence_version", "sequence_hash", "run_id", "request", "started_at",
        "is_dryrun", "no_sample", "sample_zero", "pyrometer_emissivity", "laser_test_id",
        "laser_meter_ratio", "laser_source_mj", "laser_meter_mj", "actor", "notes",
    })

    async def open_growth(self, **fields) -> int:
        """A growth starts: outcome 'running' until close_growth."""
        unknown = set(fields) - self._GROWTH_COLUMNS
        if unknown:
            raise ValueError(f"not growth columns: {sorted(unknown)}")
        if isinstance(fields.get("request"), (dict, list)):
            fields["request"] = json.dumps(fields["request"])
        fields.setdefault("started_at", time.time())
        names = ["growth_uuid", *fields]
        async with self.conn.execute(
            f"INSERT INTO growth ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            (str(uuid4()), *fields.values()),
        ) as cursor:
            await self.conn.commit()
            return cursor.lastrowid

    async def set_growth_request(self, growth_id: int, request) -> None:
        await self.conn.execute("UPDATE growth SET request = ? WHERE growth_id = ?",
                                (json.dumps(request), growth_id))
        await self.conn.commit()

    async def close_growth(self, growth_id: int, outcome: str, message: str | None = None,
                           ended_at: float | None = None) -> None:
        await self.conn.execute(
            "UPDATE growth SET outcome = ?, message = ?, ended_at = ? WHERE growth_id = ?",
            (outcome, message, ended_at if ended_at is not None else time.time(), growth_id))
        await self.conn.commit()

    async def interrupt_running_growths(self) -> int:
        """Growths a stopped node left 'running': it is not known how they ended."""
        async with self.conn.execute(
            "UPDATE growth SET outcome = 'interrupted', ended_at = COALESCE("
            "(SELECT MAX(ended_at) FROM growth_train t WHERE t.growth_id = growth.growth_id), started_at), "
            "message = 'the experiment node stopped while this growth was open' "
            "WHERE outcome = 'running'"
        ) as cursor:
            n = cursor.rowcount
        await self.conn.commit()
        return n

    async def add_growth_recording(self, growth_id: int, record_name: str, record_uuid: str | None = None) -> None:
        await self.conn.execute(
            "INSERT OR IGNORE INTO growth_recording (growth_id, record_name, record_uuid, added_at) "
            "VALUES (?, ?, ?, ?)", (growth_id, record_name, record_uuid, time.time()))
        await self.conn.commit()

    async def add_train(self, growth_id: int, train: dict) -> tuple[int, int | None]:
        """One fire of a growth, and the layer it went into: returns (train_id, layer_id).

        A deposition train (kind 'deposition', pulses fired) extends the growth's last
        layer when it is on the same material, else starts the next one; a layer's
        first fire gives its conditions, every fire widens its min/max. Merging on the
        material, not the slot, when the material is known: the same target moved to
        another slot is the same film. A pre-ablation, or a train that fired nothing,
        belongs to no layer.
        """
        t = dict(train)
        layer_id = None
        fired = int(t.get("pulses_fired") or 0)
        if t.get("kind") == "deposition" and fired > 0:
            async with self.conn.execute(
                "SELECT * FROM growth_layer WHERE growth_id = ? ORDER BY seq DESC LIMIT 1", (growth_id,)
            ) as cursor:
                last = await cursor.fetchone()
            key = (t.get("material") or None, t.get("target_id"))
            same = last is not None and (
                (key[0] is not None and last["material"] == key[0])
                or (key[0] is None and last["material"] is None and last["target_id"] == key[1]))
            temps = [v for v in (t.get("temperature_start"), t.get("temperature_end")) if v is not None]
            press = [v for v in (t.get("pressure_start"), t.get("pressure_end")) if v is not None]
            if same:
                layer_id = last["layer_id"]
                temps += [v for v in (last["temperature_min"], last["temperature_max"]) if v is not None]
                press += [v for v in (last["pressure_min"], last["pressure_max"]) if v is not None]
                await self.conn.execute(
                    """UPDATE growth_layer SET num_pulse = num_pulse + ?, ended_at = ?,
                       temperature_min = ?, temperature_max = ?, pressure_min = ?, pressure_max = ?
                       WHERE layer_id = ?""",
                    (fired, t.get("ended_at"), min(temps, default=None), max(temps, default=None),
                     min(press, default=None), max(press, default=None), layer_id))
            else:
                seq = 0 if last is None else last["seq"] + 1
                cursor = await self.conn.execute(
                    """INSERT INTO growth_layer (growth_id, seq, step_id, target_id, material, num_pulse,
                       rate_hz, meter_mj, source_mj, started_at, ended_at, temperature, pressure,
                       sample_angle, mask_position, temperature_min, temperature_max, pressure_min,
                       pressure_max) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (growth_id, seq, t.get("step_id"), t.get("target_id"), t.get("material"), fired,
                     t.get("rate_hz"), t.get("meter_mj"), t.get("source_mj"), t.get("started_at"),
                     t.get("ended_at"), t.get("temperature_start"), t.get("pressure_start"),
                     t.get("sample_angle"), t.get("mask_start"), min(temps, default=None),
                     max(temps, default=None), min(press, default=None), max(press, default=None)))
                layer_id = cursor.lastrowid
        columns = ("layer_id", "kind", "step_id", "target_id", "material", "pulses_requested",
                   "pulses_fired", "rate_hz", "shutter_away", "started_at", "ended_at", "sample_angle",
                   "mask_start", "mask_end", "temperature_start", "temperature_end", "pressure_start",
                   "pressure_end", "excimer_mj", "ok")
        t["layer_id"] = layer_id
        t["pulses_fired"] = fired
        t.setdefault("ok", True)
        cursor = await self.conn.execute(
            f"""INSERT INTO growth_train (growth_id, seq, {', '.join(columns)})
                VALUES (?, (SELECT COUNT(*) FROM growth_train WHERE growth_id = ?),
                        {', '.join('?' * len(columns))})""",
            (growth_id, growth_id, *(t.get(c) for c in columns)))
        train_id = cursor.lastrowid
        if t.get("started_at") is not None:
            # A held pre-ablation fired before the growth opened: the growth starts with it.
            await self.conn.execute("UPDATE growth SET started_at = ? WHERE growth_id = ? AND started_at > ?",
                                    (t["started_at"], growth_id, t["started_at"]))
        await self.conn.commit()
        return train_id, layer_id

    async def set_layer_step(self, layer_id: int, step_id: int) -> None:
        await self.conn.execute("UPDATE growth_layer SET step_id = ? WHERE layer_id = ?", (step_id, layer_id))
        await self.conn.commit()

    async def set_layer_legacy_experiment(self, layer_id: int, experiment_id: int) -> None:
        await self.conn.execute("UPDATE growth_layer SET legacy_experiment_id = ? WHERE layer_id = ?",
                                (experiment_id, layer_id))
        await self.conn.commit()

    async def get_layer(self, layer_id: int) -> dict | None:
        async with self.conn.execute("SELECT * FROM growth_layer WHERE layer_id = ?", (layer_id,)) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_growth(self, growth_id: int) -> dict | None:
        """One growth with its layers, trains and recordings, as plain dicts."""
        async with self.conn.execute("SELECT * FROM growth WHERE growth_id = ?", (growth_id,)) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        growth = dict(row)
        for key, sql in (
            ("layers", "SELECT * FROM growth_layer WHERE growth_id = ? ORDER BY seq"),
            ("trains", "SELECT * FROM growth_train WHERE growth_id = ? ORDER BY seq"),
            ("recordings", "SELECT * FROM growth_recording WHERE growth_id = ? ORDER BY added_at"),
        ):
            async with self.conn.execute(sql, (growth_id,)) as cursor:
                growth[key] = [dict(r) for r in await cursor.fetchall()]
        return growth

    async def growth_summaries(self, growth_ids: list[int]) -> dict[int, dict]:
        """Per growth: its layers (seq, material, pulses), recording names and number of
        trains, for a listing."""
        if not growth_ids:
            return {}
        marks = ", ".join("?" * len(growth_ids))
        out: dict[int, dict] = {g: {"layers": [], "recordings": [], "n_trains": 0} for g in growth_ids}
        async with self.conn.execute(
            f"SELECT * FROM growth_layer WHERE growth_id IN ({marks}) ORDER BY growth_id, seq", growth_ids
        ) as cursor:
            for r in await cursor.fetchall():
                out[r["growth_id"]]["layers"].append(dict(r))
        async with self.conn.execute(
            f"SELECT growth_id, record_name FROM growth_recording WHERE growth_id IN ({marks}) "
            "ORDER BY added_at", growth_ids
        ) as cursor:
            for r in await cursor.fetchall():
                out[r["growth_id"]]["recordings"].append(r["record_name"])
        async with self.conn.execute(
            f"SELECT growth_id, COUNT(*) FROM growth_train WHERE growth_id IN ({marks}) GROUP BY growth_id",
            growth_ids
        ) as cursor:
            for r in await cursor.fetchall():
                out[r[0]]["n_trains"] = r[1]
        return out

    async def growth_ids_for_recording(self, record_name: str) -> list[int]:
        async with self.conn.execute(
            "SELECT growth_id FROM growth_recording WHERE record_name = ? ORDER BY growth_id", (record_name,)
        ) as cursor:
            return [r[0] for r in await cursor.fetchall()]

    async def layers_for_steps(self, step_ids: list[int]) -> dict[int, dict]:
        """step_id -> {growth_id, layer_id, layer_seq}: the growth layer a journal step
        grew, through the layer's own step (a sequence_layer step) or a train's (a
        perform_deposition step)."""
        if not step_ids:
            return {}
        marks = ", ".join("?" * len(step_ids))
        out: dict[int, dict] = {}
        async with self.conn.execute(
            f"""SELECT t.step_id, l.growth_id, l.layer_id, l.seq FROM growth_train t
                JOIN growth_layer l ON l.layer_id = t.layer_id
                WHERE t.step_id IN ({marks}) ORDER BY t.seq""", step_ids
        ) as cursor:
            for r in await cursor.fetchall():
                out.setdefault(r[0], {"growth_id": r[1], "layer_id": r[2], "layer_seq": r[3]})
        async with self.conn.execute(
            f"SELECT step_id, growth_id, layer_id, seq FROM growth_layer WHERE step_id IN ({marks})", step_ids
        ) as cursor:
            for r in await cursor.fetchall():
                out[r[0]] = {"growth_id": r[1], "layer_id": r[2], "layer_seq": r[3]}
        return out

    async def latest_growth_for_sample(self, sample_id: int):
        async with self.conn.execute(
            "SELECT * FROM growth WHERE sample_id = ? AND COALESCE(state, 'active') != 'retired' "
            "AND no_sample = 0 ORDER BY started_at DESC, growth_id DESC LIMIT 1", (sample_id,)
        ) as cursor:
            return await cursor.fetchone()

    async def list_tables(self):
        async with self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as cursor:
            return await cursor.fetchall()

    async def get_table_columns(self, table_name: str):
        async with self.conn.execute(f"PRAGMA table_info({table_name})") as cursor:
            return await cursor.fetchall()

    async def add_table_column(self, table_name: str, column_name: str, column_type: str = "TEXT") -> None:
        await self.conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
        await self.conn.commit()

    async def rename_table_column(self, table_name: str, old_column_name: str, new_column_name: str) -> None:
        await self.conn.execute(
            f"ALTER TABLE {table_name} RENAME COLUMN {old_column_name} TO {new_column_name}"
        )
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None
