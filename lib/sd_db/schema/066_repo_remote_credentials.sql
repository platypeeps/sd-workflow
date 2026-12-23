-- A repo row's remote drops the credentials its origin URL carried
-- (sd:15360): `repos.add` stored an https://user:token@host origin as
-- written, and every repo listing showed the token. `repos.add` now
-- stores `remote_url.without_credentials` of it; this file applies the same
-- rule to the rows stored before. An http(s) URL loses its whole user
-- part; any other scheme keeps its user and loses a password. The
-- authority ends at the first '/', '?' or '#', and its last '@' ends
-- the user part: rtrim(a, replace(a, '@', '')) keeps `a` up to that '@'.
--
-- A replay changes nothing: a cleaned remote matches no row. The
-- reverse moves the version only, as the credentials are gone:
--
--   PRAGMA user_version = 65;
WITH url AS (
    SELECT path,
        substr(remote, 1, instr(remote, '://') + 2) AS head,
        lower(substr(remote, 1, instr(remote, '://') - 1)) AS scheme,
        substr(remote, instr(remote, '://') + 3) AS rest
    FROM repo
    WHERE instr(remote, '://') > 1
), bounded AS (
    SELECT path, head, scheme, rest,
        min(CASE instr(rest, '/') WHEN 0 THEN length(rest) + 1 ELSE instr(rest, '/') END,
            CASE instr(rest, '?') WHEN 0 THEN length(rest) + 1 ELSE instr(rest, '?') END,
            CASE instr(rest, '#') WHEN 0 THEN length(rest) + 1 ELSE instr(rest, '#') END) AS ends
    FROM url
    WHERE scheme GLOB '[a-z]*' AND NOT scheme GLOB '*[^a-z0-9+.-]*'
), authority AS (
    SELECT path, head, scheme, rest,
        length(rtrim(substr(rest, 1, ends - 1),
                     replace(substr(rest, 1, ends - 1), '@', ''))) AS at
    FROM bounded
), parts AS (
    SELECT path, head, substr(rest, at + 1) AS tail,
        CASE WHEN scheme IN ('http', 'https') THEN ''
             WHEN instr(substr(rest, 1, at - 1), ':') > 0
                 THEN substr(rest, 1, instr(substr(rest, 1, at - 1), ':') - 1)
             ELSE substr(rest, 1, at - 1) END AS user,
        substr(rest, 1, at - 1) AS userinfo
    FROM authority
    WHERE at > 0
)
UPDATE repo
SET remote = parts.head || CASE parts.user WHEN '' THEN '' ELSE parts.user || '@' END || parts.tail
FROM parts
WHERE repo.path = parts.path AND parts.user != parts.userinfo;
