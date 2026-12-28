-- Migration 004: an uploaded file may come with a column mapping, and a file the
-- worker cannot use gives a coded error.
--
-- Until now injection_name named the file's one production column and every other
-- column became a participant, named by its header. column_mapping says instead
-- which column is what, so that a DSO's file can be used as it is:
--   {"consumers": {"<name in the key>": "<column>"}, "injection": ["<column>"]}
-- Its injection columns replace injection_name, which is then NULL. The FILE
-- branch of ck_generation_source requires one of the two.
--
-- error_code (FILE_EMPTY, FILE_CONSUMER_COLUMNS_MISSING, ...) and error_params
-- sit beside error_message, whose free text the web app could not translate.
--
-- Run it before deploying the images that use the columns. The current ones
-- ignore them.

BEGIN;

ALTER TABLE generation
    ADD COLUMN IF NOT EXISTS column_mapping JSONB       NULL,
    ADD COLUMN IF NOT EXISTS error_code     VARCHAR(64) NULL,
    ADD COLUMN IF NOT EXISTS error_params   JSONB       NULL;

ALTER TABLE generation DROP CONSTRAINT IF EXISTS ck_generation_source;
ALTER TABLE generation ADD CONSTRAINT ck_generation_source CHECK (
    (source = 1
        AND file_storage_key IS NOT NULL
        AND file_name        IS NOT NULL
        AND (injection_name IS NOT NULL OR column_mapping IS NOT NULL))
 OR (source = 2
        AND id_sharing_operation IS NOT NULL
        AND period_start         IS NOT NULL
        AND period_end           IS NOT NULL
        AND period_start <= period_end)
);

INSERT INTO schema_version (version, description)
VALUES (4, 'Column mapping of an uploaded file, coded file errors')
ON CONFLICT DO NOTHING;

COMMIT;
