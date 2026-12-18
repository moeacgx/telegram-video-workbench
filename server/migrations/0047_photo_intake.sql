ALTER TABLE intake_assets
  DROP CONSTRAINT intake_assets_media_kind_check,
  ADD CONSTRAINT intake_assets_media_kind_check
    CHECK (media_kind IN ('video', 'photo', 'document'));
