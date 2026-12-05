-- One further explicit chapter boundary (Era 3, Shared Purpose v4). No data rewrite.
ALTER TABLE society_eras DROP CONSTRAINT society_eras_id_check;
ALTER TABLE society_eras DROP CONSTRAINT society_eras_check;
ALTER TABLE society_eras ADD CONSTRAINT society_eras_id_check CHECK (id IN (1,2,3));
ALTER TABLE society_eras ADD CONSTRAINT society_eras_check CHECK (
    id=1
    OR (id=2 AND purpose='building-a-society-v3' AND length(purpose_sha256)=64
        AND length(reference)>0 AND length(approved_by)>0)
    OR (id=3 AND purpose='building-a-society-v4' AND length(purpose_sha256)=64
        AND length(reference)>0 AND length(approved_by)>0));
