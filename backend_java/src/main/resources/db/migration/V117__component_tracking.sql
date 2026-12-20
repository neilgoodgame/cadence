-- Issue #690: per-part component tracking. Components become athlete-owned parts with a type,
-- brand and hours/ride counters, and their bike fitting moves to component_installation rows so
-- a part can follow its athlete from bike to bike (power-meter pedals, wheelsets - #695 builds
-- the move/unfit actions on this).
--
-- Totals are kept in sync with linked activities by GearMileageService from here on, on exactly
-- the bike-change paths (#689/PR #707 invariant). No total is recomputed by this migration:
-- existing km values are user-entered or import-carried baselines and are kept as-is; new
-- installations start their tracking window at the migration date (we don't know the real fitting
-- date, per #690), and components created through the API afterwards backfill from the window.
--
-- Installation-window rules (no-overlap per component, one-open-per-component beyond the index
-- below, one-component-per-type-per-bike) are enforced in the service layer; the partial unique
-- index here only hard-guarantees the one-open-per-component case.

ALTER TABLE component
    ADD COLUMN type VARCHAR(20) NOT NULL DEFAULT 'other',
    ADD COLUMN brand VARCHAR(150) NOT NULL DEFAULT '',
    ADD COLUMN hours DOUBLE PRECISION NOT NULL DEFAULT 0,
    ADD COLUMN rides INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN retired_on DATE,
    ADD COLUMN limit_hours DOUBLE PRECISION,
    ADD COLUMN limit_days INTEGER,
    ADD COLUMN athlete_id VARCHAR(40) REFERENCES users (id) ON DELETE CASCADE,
    ALTER COLUMN limit_km DROP NOT NULL,
    ALTER COLUMN name SET DEFAULT '',
    ADD CONSTRAINT component_type_check CHECK (type IN (
        'chain', 'cassette', 'chainrings', 'tyre_front', 'tyre_rear', 'inner_tube',
        'tubeless_sealant', 'brake_pads', 'brake_rotors', 'brake_fluid', 'bar_tape',
        'cables_housing', 'bottom_bracket', 'jockey_wheels', 'headset', 'hubs_bearings',
        'saddle', 'pedals', 'wheelset', 'power_meter', 'other'
    ));

CREATE TABLE component_installation (
    id           BIGSERIAL    PRIMARY KEY,
    component_id VARCHAR(40)  NOT NULL REFERENCES component (id) ON DELETE CASCADE,
    bike_id      VARCHAR(40)  NOT NULL REFERENCES bike (id) ON DELETE CASCADE,
    installed_on DATE         NOT NULL,
    removed_on   DATE
);

CREATE UNIQUE INDEX uq_one_open_installation ON component_installation (component_id)
    WHERE removed_on IS NULL;
CREATE INDEX idx_installation_component ON component_installation (component_id);
CREATE INDEX idx_installation_bike ON component_installation (bike_id);

-- Data migration: every existing component keeps its (legacy) identity as type 'other', gains an
-- athlete via its bike, and gets one open installation fitted to its current bike from the
-- migration date - the bike_id column is dropped below, so this insert must run first.
INSERT INTO component_installation (component_id, bike_id, installed_on)
SELECT c.id, c.bike_id, CURRENT_DATE
FROM component c;

UPDATE component c
SET athlete_id = b.athlete_id
FROM bike b
WHERE c.bike_id = b.id;

-- The old NOT NULL bike_id chain guaranteed every component had exactly one bike, so every row
-- above gained an athlete; unfitted parts (athlete_id set, no installation) are the new normal
-- from here on.
ALTER TABLE component ALTER COLUMN athlete_id SET NOT NULL;

CREATE INDEX idx_component_athlete ON component (athlete_id);

ALTER TABLE component DROP COLUMN bike_id;
