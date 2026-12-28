-- Ids of the MFA keys the stored records need (never key material): one
-- "seed:<id>" or "pepper:<id>" per line. Used by backup.sh and restore_drill.sh.
SELECT DISTINCT 'seed:' || split_part(key, ':', 2) FROM otp_totp_totpdevice WHERE key ~ '^enc[12]:'
UNION
SELECT DISTINCT 'pepper:' || pepper_id FROM users_recoverycodedigest WHERE pepper_id <> ''
UNION
SELECT DISTINCT 'pepper:' || substr(token, 2, 1) FROM otp_static_statictoken WHERE token LIKE '$%'
ORDER BY 1;
