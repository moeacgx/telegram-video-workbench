-- 0051: Defer Telegram photo original downloads to background preparation.
-- Allows albums and mixed video+photo submissions to open instantly in the editor
-- and download verified Telegram photo originals in publish_preparations.

ALTER TABLE draft_photos ALTER COLUMN attachment_id DROP NOT NULL;

ALTER TABLE frames ADD COLUMN photo_id uuid;

UPDATE frames f
SET photo_id = dp.photo_id
FROM draft_photos dp
WHERE f.source_kind = 'photo'
  AND f.photo_id IS NULL
  AND dp.draft_id = f.draft_id
  AND dp.asset_id = f.asset_id
  AND dp.attachment_id = f.image_attachment_id;

ALTER TABLE frames DROP CONSTRAINT frames_image_source;
ALTER TABLE frames ADD CONSTRAINT frames_image_source CHECK (
  (source_kind = 'frame' AND ms IS NOT NULL AND file_name IS NULL)
  OR (source_kind = 'upload' AND ms IS NULL AND origin_id IS NULL AND image_attachment_id IS NOT NULL)
  OR (source_kind = 'photo' AND ms IS NULL AND origin_id IS NULL AND (image_attachment_id IS NOT NULL OR photo_id IS NOT NULL))
);

ALTER TABLE drafts DROP CONSTRAINT drafts_cover_source;
ALTER TABLE drafts ADD CONSTRAINT drafts_cover_source CHECK (
     (cover_kind IS NULL     AND cover_attachment_id IS NULL     AND cover_frame_id IS NULL     AND cover_name IS NULL)
  OR (cover_kind = 'upload'  AND (cover_attachment_id IS NOT NULL OR cover_photo_id IS NOT NULL) AND cover_frame_id IS NULL AND cover_name IS NOT NULL)
  OR (cover_kind = 'frame'   AND cover_attachment_id IS NULL     AND cover_frame_id IS NOT NULL AND cover_name IS NOT NULL)
);

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT UPDATE (attachment_id) ON draft_photos TO wvb_api;
  END IF;
END $$;
