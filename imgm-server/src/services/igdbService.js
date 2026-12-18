/**
 * IGDB Service
 *
 * Wraps the IGDB v4 API (https://api-docs.igdb.com).
 * IGDB authenticates through Twitch's OAuth2 Client Credentials flow, so we
 * fetch an app access token, cache it in memory, and refresh it on expiry
 * (or when IGDB rejects it with a 401).
 *
 * All queries use IGDB's Apicalypse syntax in the POST body, and every
 * response is mapped to the shape of our Prisma `Game` model.
 */
import 'dotenv/config';
import { setTimeout as delay } from 'node:timers/promises';

const TWITCH_TOKEN_URL = 'https://id.twitch.tv/oauth2/token';
const IGDB_BASE_URL = 'https://api.igdb.com/v4';
const IGDB_IMAGE_BASE = 'https://images.igdb.com/igdb/image/upload';

const SEARCH_CACHE_TTL = 5 * 60 * 1000;        // 5 minutes
const POPULAR_CACHE_TTL = 6 * 60 * 60 * 1000;  // 6 hours
const TOKEN_EXPIRY_BUFFER = 60 * 1000;         // refresh 60s before actual expiry
// IGDB answers in a second or two; a request hanging longer than this is given up
// (without it, a stuck connection would keep a page, or a Steam import, waiting forever)
const REQUEST_TIMEOUT = 15 * 1000;
const RATE_LIMIT_RETRY = 1000;                 // wait this long after a 429, then try once more

// ---------------------------------------------------------------------------
// Taking turns
// ---------------------------------------------------------------------------
// IGDB allows 4 requests a second and 8 open at once, for the whole site (every player
// shares them). Requests take turns here: at most 4 start in any second and 8 are open,
// and the rest wait a moment instead of failing. Before this, a burst of searches went
// out together and IGDB refused some: in the launch check (2026-11-08), 3 of 12
// searches made at the same moment failed.
const PER_SECOND = 4;
const MAX_OPEN = 8;
const startedAt = []; // when the requests of the last second started
const queue = []; // resolvers of the requests waiting for their turn
let open = 0;
let wakeUp = null;

const nextTurns = () => {
  while (queue.length > 0) {
    const now = Date.now();
    while (startedAt.length > 0 && now - startedAt[0] >= 1000) startedAt.shift();
    if (open >= MAX_OPEN) return; // a request finishing calls this again
    if (startedAt.length >= PER_SECOND) {
      // Try again when the oldest start leaves the one-second window
      if (!wakeUp) {
        wakeUp = setTimeout(() => {
          wakeUp = null;
          nextTurns();
        }, 1000 - (now - startedAt[0]) + 5);
      }
      return;
    }
    startedAt.push(now);
    open += 1;
    queue.shift()();
  }
};
const takeTurn = () =>
  new Promise((resolve) => {
    queue.push(resolve);
    nextTurns();
  });
const endTurn = () => {
  open -= 1;
  nextTurns();
};

const GAME_FIELDS = `fields name, slug, summary, first_release_date, release_dates.date, cover.image_id,
  artworks.image_id, artworks.artwork_type, artworks.alpha_channel, artworks.width, artworks.height,
  screenshots.image_id, genres.name, platforms.name, videos.video_id, videos.name,
  involved_companies.developer, involved_companies.publisher, involved_companies.company.name,
  websites.url, websites.type;`;

// Artwork types usable as a hero background, best first (IGDB /artwork_types).
// Logos, icons, and alternative covers are excluded.
const HERO_ARTWORK_PRIORITY = {
  2: 0, // key art without logo
  1: 1, // artwork
  3: 2, // key art with logo
  4: 3, // concept art
};

// IGDB platform names are verbose — shorten the common ones for UI tags.
const PLATFORM_NAME_MAP = {
  'PC (Microsoft Windows)': 'PC',
  'Legacy Mobile Device': 'Mobile',
};

// ---------------------------------------------------------------------------
// Token handling
// ---------------------------------------------------------------------------

let tokenCache = { accessToken: null, expiresAt: 0 };
let tokenRequest = null; // in-flight promise so concurrent callers share one request

const requestNewToken = async () => {
  const { TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET } = process.env;
  if (!TWITCH_CLIENT_ID || !TWITCH_CLIENT_SECRET) {
    throw new Error('[IGDB] TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET must be set in .env');
  }

  const params = new URLSearchParams({
    client_id: TWITCH_CLIENT_ID,
    client_secret: TWITCH_CLIENT_SECRET,
    grant_type: 'client_credentials',
  });

  const response = await fetch(`${TWITCH_TOKEN_URL}?${params}`, { method: 'POST', signal: AbortSignal.timeout(REQUEST_TIMEOUT) });
  if (!response.ok) {
    throw new Error(`[IGDB] Twitch token request failed with status ${response.status}`);
  }

  const data = await response.json();
  tokenCache = {
    accessToken: data.access_token,
    expiresAt: Date.now() + data.expires_in * 1000 - TOKEN_EXPIRY_BUFFER,
  };
  return tokenCache.accessToken;
};

const getAccessToken = async () => {
  if (tokenCache.accessToken && Date.now() < tokenCache.expiresAt) {
    return tokenCache.accessToken;
  }
  if (!tokenRequest) {
    tokenRequest = requestNewToken().finally(() => {
      tokenRequest = null;
    });
  }
  return tokenRequest;
};

const clearToken = () => {
  tokenCache = { accessToken: null, expiresAt: 0 };
};

// ---------------------------------------------------------------------------
// Core request
// ---------------------------------------------------------------------------

/**
 * POSTs an Apicalypse query to an IGDB endpoint.
 * Waits its turn first (at most 4 a second, see Taking turns). Retries once with a
 * fresh token if IGDB responds with 401, and once after a second if it still responds
 * with 429 (over IGDB's 4 requests a second, which every player shares).
 */
const igdbRequest = async (endpoint, body, retried = {}) => {
  const accessToken = await getAccessToken();

  // Wait for a turn (see Taking turns), and give it back once IGDB has answered
  await takeTurn();
  let response;
  try {
    response = await fetch(`${IGDB_BASE_URL}/${endpoint}`, {
      method: 'POST',
      headers: {
        'Client-ID': process.env.TWITCH_CLIENT_ID,
        Authorization: `Bearer ${accessToken}`,
        'Content-Type': 'text/plain',
        Accept: 'application/json',
      },
      body,
      signal: AbortSignal.timeout(REQUEST_TIMEOUT),
    });
  } finally {
    endTurn();
  }

  if (response.status === 401 && !retried.token) {
    clearToken();
    return igdbRequest(endpoint, body, { ...retried, token: true });
  }

  if (response.status === 429 && !retried.rate) {
    await delay(RATE_LIMIT_RETRY);
    return igdbRequest(endpoint, body, { ...retried, rate: true });
  }

  if (!response.ok) {
    const error = new Error(`[IGDB] ${endpoint} request failed with status ${response.status}`);
    error.status = response.status;
    throw error;
  }

  return response.json();
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

export const igdbImageUrl = (imageId, size = 't_cover_big') =>
  imageId ? `${IGDB_IMAGE_BASE}/${size}/${imageId}.jpg` : null;

/**
 * Upgrades a raw IGDB image `url` field (e.g. "//images.igdb.com/.../t_thumb/co1q1f.jpg")
 * to an absolute URL at the requested size.
 */
export const upscaleImageUrl = (url, size = 't_cover_big') => {
  if (!url) return null;
  const absolute = url.startsWith('//') ? `https:${url}` : url;
  return absolute.replace('t_thumb', size);
};

// Escape characters that would break out of an Apicalypse string literal.
const escapeSearch = (query) => query.replace(/\\/g, '\\\\').replace(/"/g, '\\"');

const findCompany = (involvedCompanies = [], role) =>
  involvedCompanies.find((ic) => ic[role])?.company?.name ?? null;

/**
 * Picks landscape, opaque artworks suitable for a full-width hero,
 * falling back to screenshots when a game has none.
 */
const pickHeroImages = (artworks = [], screenshots = []) => {
  const priority = (a) => HERO_ARTWORK_PRIORITY[a.artwork_type ?? 1];
  const heroArtworks = artworks
    .filter((a) => priority(a) !== undefined && !a.alpha_channel && a.width > a.height)
    .sort((a, b) => priority(a) - priority(b) || b.width - a.width);

  const source = heroArtworks.length > 0 ? heroArtworks : screenshots;
  return source.map((a) => igdbImageUrl(a.image_id, 't_1080p')).filter(Boolean);
};

/**
 * Maps a raw IGDB game object to our Prisma `Game` shape.
 */
// Where to buy: IGDB's website types for stores, the order the game page shows them,
// and each store's real domain (a link elsewhere is dropped: data can be wrong)
const STORES = [
  { type: 13, key: 'steam', name: 'Steam', domain: 'steampowered.com' },
  { type: 17, key: 'gog', name: 'GOG', domain: 'gog.com' },
  { type: 16, key: 'epic', name: 'Epic Games', domain: 'epicgames.com' },
  { type: 23, key: 'playstation', name: 'PlayStation Store', domain: 'playstation.com' },
  { type: 22, key: 'xbox', name: 'Xbox Store', domain: 'xbox.com' },
  { type: 24, key: 'nintendo', name: 'Nintendo eShop', domain: 'nintendo.com' },
  { type: 15, key: 'itch', name: 'itch.io', domain: 'itch.io' },
];

const pickStores = (websites = []) =>
  STORES.flatMap((store) => {
    const site = websites.find((w) => w.type === store.type && w.url);
    if (!site) return [];
    try {
      const url = new URL(site.url);
      const host = url.hostname.toLowerCase();
      const ok = url.protocol === 'https:' && (host === store.domain || host.endsWith(`.${store.domain}`));
      return ok ? [{ key: store.key, name: store.name, url: url.toString() }] : [];
    } catch {
      return [];
    }
  });

/**
 * When a game came out, or null when IGDB has no date for it at all (a game just
 * revealed, like The Lord of the Rings: Legolas), which IMGM treats as not out yet.
 * IGDB leaves first_release_date empty for early access, alpha and beta games too
 * (Dwarf Fortress, Friday Night Funkin'), but they're playable and lists their dated
 * releases: the earliest of those is when players could first play it.
 * `raw` needs first_release_date and release_dates.date.
 */
const releaseDateOf = (raw) => {
  const seconds = raw.first_release_date
    ?? Math.min(...(raw.release_dates ?? []).map((r) => r.date).filter(Number.isFinite));
  return Number.isFinite(seconds) ? new Date(seconds * 1000) : null;
};

export const mapIgdbGame = (raw) => {
  return {
    id: raw.id,
    title: raw.name,
    slug: raw.slug,
    description: raw.summary ?? null,
    releaseDate: releaseDateOf(raw),
    coverUrl: igdbImageUrl(raw.cover?.image_id, 't_cover_big'),
    artworks: pickHeroImages(raw.artworks, raw.screenshots),
    // In-game screenshots for the game page gallery (full HD; thumbnails swap the size)
    screenshots: (raw.screenshots ?? [])
      .map((s) => igdbImageUrl(s.image_id, 't_1080p'))
      .filter(Boolean)
      .slice(0, MAX_SCREENSHOTS),
    genres: (raw.genres ?? []).map((g) => g.name),
    platforms: (raw.platforms ?? []).map((p) => PLATFORM_NAME_MAP[p.name] ?? p.name),
    developer: findCompany(raw.involved_companies, 'developer'),
    publisher: findCompany(raw.involved_companies, 'publisher'),
    videos: (raw.videos ?? [])
      .filter((v) => v.video_id)
      .map((v) => ({ name: v.name ?? 'Trailer', youtubeId: v.video_id })),
    stores: pickStores(raw.websites), // [] = IGDB knows no store for it
  };
};

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

// IGDB game types worth reviewing (IGDB /game_types): main game, DLC, expansion,
// standalone expansion, remake, remaster, expanded game, port.
// Hidden from search: bundles (this is a review site, not a store), mods, episodes,
// seasons, forks, packs and updates.
const REVIEWABLE_GAME_TYPES = [0, 1, 2, 4, 8, 9, 10, 11];

const MAX_SCREENSHOTS = 24;

const searchCache = new Map(); // lowercased query -> { expiresAt, results }
let popularCache = { expiresAt: 0, results: null };

/**
 * Searches IGDB for games matching `query`.
 */
// IGDB's `search` orders by text match only (and can't be combined with `sort`),
// so "hades" returned a 1995 shooter before Supergiant's Hades. We fetch a wider
// set of matches with their popularity and re-rank them ourselves.
const SEARCH_CANDIDATES = 50;
const SEARCH_FIELDS = GAME_FIELDS.replace(/;\s*$/, ', total_rating_count, hypes;');

const ROMAN_NUMERALS = { ii: '2', iii: '3', iv: '4', v: '5', vi: '6', vii: '7', viii: '8', ix: '9', x: '10' };

// "The Witcher 3: Wild Hunt" → "the witcher 3 wild hunt", "Hades II" → "hades 2"
// (so punctuation and roman numerals don't block a match)
const normalizeTitle = (title) =>
  title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, ' ')
    .trim()
    .split(' ')
    .map((word) => ROMAN_NUMERALS[word] ?? word)
    .join(' ');

/**
 * Best matches first. Each game gets a score:
 *   popularity  log10(1 + IGDB rating count), or hype for upcoming games:
 *               10 ratings → 1, 100 → 2, 1,000 → 3
 *   + match     exact title +1.5, title starts with the query +0.5
 * The log keeps popularity from drowning out the match: an obscure exact match
 * ("Zelda", 1989) loses to a famous partial one ("The Legend of Zelda: …"),
 * but the right title still wins between games of similar popularity.
 * Ties keep IGDB's own order.
 */
const rankSearchResults = (games, query) => {
  const q = normalizeTitle(query);
  const score = (game) => {
    const title = normalizeTitle(game.name ?? '');
    const match = title === q ? 1.5 : title.startsWith(q) ? 0.5 : 0;
    return Math.log10(1 + (game.total_rating_count ?? game.hypes ?? 0)) + match;
  };

  return games
    .map((game, index) => ({ game, index, score: score(game) }))
    .sort((a, b) => b.score - a.score || a.index - b.index)
    .map(({ game }) => game);
};

// IGDB stores times in seconds; we show hours with one decimal (9000 → 2.5)
const toHours = (seconds) => (seconds ? Math.round(seconds / 360) / 10 : null);

// Players' reports can be nonsense, mostly for brand-new games: GTA VI came back as 4121h
// normally, 837h rushed and 180h for 100% (2026-12-18). Such a set says nothing, so the game
// is treated as unreported ("length unknown"): otherwise it fails every length rule in Play
// Next and its card shows 4121h. Real lengths go rushed ≤ normal ≤ 100% (a little slack for
// games with few reports), and no game takes 1000h to beat.
const MAX_HOURS_TO_BEAT = 1000;
export const plausibleTimes = ({ rushed, normal, completionist }) => {
  const known = [rushed, normal, completionist].filter((hours) => hours != null);
  return (
    known.every((hours) => hours <= MAX_HOURS_TO_BEAT) &&
    known.every((hours, i) => i === 0 || hours >= known[i - 1] * 0.9)
  );
};

/**
 * How long games take to beat, from IGDB players' reports, for many games in ONE
 * request: Map id → { normal, rushed, completionist, reports } (hours). Games nobody
 * has reported, or whose reports make no sense (plausibleTimes), are missing from the map.
 */
export const getTimesToBeat = async (ids) => {
  if (ids.length === 0) return new Map();
  const rows = await igdbRequest(
    'game_time_to_beats',
    `fields game_id, hastily, normally, completely, count; where game_id = (${ids.join(',')}); limit ${ids.length};`
  );
  return new Map(
    rows
      .map((row) => [
        row.game_id,
        { normal: toHours(row.normally), rushed: toHours(row.hastily), completionist: toHours(row.completely), reports: row.count ?? 0 },
      ])
      .filter(([, times]) => plausibleTimes(times))
  );
};

// ---------------------------------------------------------------------------
// Steam: which IGDB game each Steam app is
// ---------------------------------------------------------------------------

// IGDB links games to stores in /external_games; Steam is source 1 (/external_game_sources).
// The old `category = 1` filter silently matches nothing now.
const STEAM_SOURCE = 1;
const STEAM_UIDS_PER_QUERY = 250; // ~10 bytes each: 10 queries stay under IGDB's 32 KB body limit
const MULTIQUERY_MAX = 10;        // IGDB runs at most 10 queries in one multiquery request
export const STEAM_APPIDS_PER_REQUEST = STEAM_UIDS_PER_QUERY * MULTIQUERY_MAX;
// Everything a library card needs, for the linked game and for the main game of an edition
const STEAM_FIELDS = `fields uid, game.name, game.cover.image_id, game.first_release_date, game.release_dates.date, game.game_type,
  game.platforms.name, game.version_parent.name, game.version_parent.cover.image_id, game.version_parent.game_type,
  game.version_parent.first_release_date, game.version_parent.release_dates.date, game.version_parent.platforms.name`;

// One /external_games row as IMGM keeps it (the SteamApp model)
const toSteamApp = (appid, game) => {
  // A "Game of the Year" or "Complete" edition: the game everyone reviews is its main game
  const target = game.version_parent ?? game;
  const type = target.game_type ?? 0;
  const reviewable = REVIEWABLE_GAME_TYPES.includes(type);
  return {
    appid,
    gameId: reviewable ? target.id : null,
    kind: !reviewable ? (type === 3 ? 'bundle' : 'other')
      : game.version_parent ? 'edition'
      : type === 1 || type === 2 ? 'dlc'
      : 'game',
    title: target.name ?? game.name ?? null,
    coverUrl: igdbImageUrl(target.cover?.image_id, 't_cover_big'),
    releaseDate: releaseDateOf(target),
    platforms: (target.platforms ?? []).map((p) => PLATFORM_NAME_MAP[p.name] ?? p.name),
  };
};

/**
 * Steam appids → Map(appid → { appid, gameId, kind, title, coverUrl, releaseDate, platforms }),
 * in as few requests as possible: one multiquery per STEAM_APPIDS_PER_REQUEST appids.
 * An appid missing from the map is one IGDB doesn't know (tools, soundtracks, very new
 * games). No appid links to two IGDB games, and the rare duplicate row is the same game,
 * so the first row per appid wins. Throws if IGDB fails: nothing is guessed.
 */
export const getGamesBySteamAppIds = async (appids) => {
  const uids = [...new Set(appids.filter((id) => Number.isSafeInteger(id) && id > 0))];
  const matches = new Map();
  for (let i = 0; i < uids.length; i += STEAM_APPIDS_PER_REQUEST) {
    const batch = uids.slice(i, i + STEAM_APPIDS_PER_REQUEST);
    const queries = [];
    for (let j = 0; j < batch.length; j += STEAM_UIDS_PER_QUERY) {
      const list = batch.slice(j, j + STEAM_UIDS_PER_QUERY).map((uid) => `"${uid}"`).join(',');
      // 250 appids, room for 500 rows: a duplicate row can't push another appid out
      queries.push(`query external_games "s${j}" { ${STEAM_FIELDS}; where external_game_source = ${STEAM_SOURCE} & uid = (${list}); limit 500; };`);
    }
    const answers = await igdbRequest('multiquery', queries.join('\n'));
    // Every query must have answered: a missing one would turn its 250 games into "not on IGDB"
    if (!Array.isArray(answers) || answers.length !== queries.length || !answers.every((a) => Array.isArray(a?.result))) {
      throw new Error('[IGDB] multiquery answered in an unexpected shape');
    }
    for (const { result } of answers) {
      for (const row of result) {
        const appid = Number(row.uid);
        if (!matches.has(appid) && row.game && typeof row.game === 'object') matches.set(appid, toSteamApp(appid, row.game));
      }
    }
  }
  return matches;
};

export const searchGames = async (query, limit = 12, { times = true } = {}) => {
  const key = `${query.trim().toLowerCase()}|${limit}|${times ? 'times' : ''}`;
  const cached = searchCache.get(key);
  if (cached && Date.now() < cached.expiresAt) {
    return cached.results;
  }

  const text = escapeSearch(query.trim());
  const where = `cover != null & version_parent = null & game_type = (${REVIEWABLE_GAME_TYPES.join(',')})`;
  // Two questions at once: IGDB's search, which only matches whole words, and titles
  // that CONTAIN the text, the most rated first, so a title typed halfway finds it
  // ("zel" → Zelda, "the wit" → The Witcher 3; the Games page searches as you type,
  // 2026-11-06). Two requests: IGDB's multiquery quietly answers nothing when one of its
  // queries uses `search`. The ranking below weighs popularity and how well titles match.
  const [words, partial] = await Promise.all([
    igdbRequest('games', `search "${text}"; ${SEARCH_FIELDS} where ${where}; limit ${SEARCH_CANDIDATES};`),
    igdbRequest('games', `${SEARCH_FIELDS} where name ~ *"${text}"* & ${where}; sort total_rating_count desc; limit ${SEARCH_CANDIDATES};`)
      .catch(() => []), // the whole-word results still stand
  ]);
  const seen = new Set();
  const candidates = [...words, ...partial].filter((raw) => !seen.has(raw.id) && seen.add(raw.id));
  const ranked = rankSearchResults(candidates, query);
  // Popularity rides along for Play Next, which uses it to skip tiny fan-made games
  const games = ranked
    .slice(0, limit)
    .map((raw) => ({ ...mapIgdbGame(raw), ratingCount: raw.total_rating_count ?? 0, hypes: raw.hypes ?? 0 }));

  // How long each one takes (Play Next uses it for "shorter ones please"; the site's
  // own search boxes don't show it, so they skip this third IGDB request). Search still
  // works if this extra lookup fails.
  const lengths = times
    ? await getTimesToBeat(games.map((game) => game.id)).catch((error) => {
      console.error('Time-to-beat lookup failed:', error.message);
      return new Map();
    })
    : new Map();
  const results = games.map((game) => ({ ...game, timeToBeat: lengths.get(game.id) ?? null }));

  searchCache.set(key, { expiresAt: Date.now() + SEARCH_CACHE_TTL, results });
  return results;
};

/**
 * Fetches a single game's full details by IGDB id. Returns null if not found.
 */
export const getGameDetails = async (id) => {
  const [raw] = await igdbRequest('games', `${GAME_FIELDS} where id = ${Number(id)};`);
  return raw ? mapIgdbGame(raw) : null;
};

/**
 * Fetches several games' full details at once (up to 500 ids), in no particular order.
 * Ids IGDB doesn't know are simply missing from the answer.
 */
export const getGamesByIds = async (ids) => {
  if (ids.length === 0) return [];
  const rows = await igdbRequest('games', `${GAME_FIELDS} where id = (${ids.map(Number).join(',')}); limit ${ids.length};`);
  return rows.map(mapIgdbGame);
};

/**
 * Fetches just the cover art URL for a game.
 */
export const getCoverArt = async (id, size = 't_cover_big') => {
  const [cover] = await igdbRequest('covers', `fields image_id; where game = ${Number(id)};`);
  return igdbImageUrl(cover?.image_id, size);
};

/**
 * Today's release dates for many games: Map(id → Date | null). The release radar
 * (lib/notifyJobs.js) asks before saying a backlog game is out, because a game saved
 * months ago keeps the date it had then, and release dates move.
 */
export const getReleaseDates = async (ids) => {
  const dates = new Map();
  for (let i = 0; i < ids.length; i += 500) {
    const batch = ids.slice(i, i + 500).map(Number);
    const rows = await igdbRequest('games', `fields first_release_date, release_dates.date; where id = (${batch.join(',')}); limit 500;`);
    for (const row of rows) dates.set(row.id, releaseDateOf(row));
  }
  return dates;
};

/**
 * Popular recent games: released in the last 2 years, sorted by rating count.
 * Cached in memory to keep Home page loads off the IGDB rate limit.
 */
// IGDB's genre ids by name ("Role-playing (RPG)" → 12), loaded once: our games store
// genre names, IGDB filters by id
let genreIds = null;
export const getGenreIds = async () => {
  if (!genreIds) {
    const genres = await igdbRequest('genres', 'fields id, name; limit 100;');
    genreIds = new Map(genres.map((g) => [g.name, g.id]));
  }
  return genreIds;
};

// The most played games of all time (most ratings on IGDB), optionally in some genres:
// games nearly everyone has played, so a visitor can rate one right away. Only main
// games (no editions or bundles). Cached a day per genre set.
const greatsCache = new Map();
const GREATS_TTL = 24 * 60 * 60 * 1000;
// all = true: games in EVERY genre given (IGDB's [a,b]); otherwise in any of them ((a,b))
export const getAllTimeGreats = async ({ genres = [], all = false, limit = 40 } = {}) => {
  const key = `${all ? 'all:' : ''}${[...genres].sort().join(',') || 'any'}`;
  const cached = greatsCache.get(key);
  if (cached && Date.now() < cached.expiresAt) return cached.results;
  const inGenres = genres.length ? ` & genres = ${all ? `[${genres.join(',')}]` : `(${genres.join(',')})`}` : '';
  const body = `${GAME_FIELDS} where cover != null & artworks != null & total_rating_count > 200 & version_parent = null & parent_game = null${inGenres}; sort total_rating_count desc; limit ${limit};`;
  const results = (await igdbRequest('games', body)).map(mapIgdbGame);
  greatsCache.set(key, { expiresAt: Date.now() + GREATS_TTL, results });
  return results;
};

export const getPopularGames = async (limit = 10) => {
  if (popularCache.results && Date.now() < popularCache.expiresAt) {
    return popularCache.results;
  }

  const twoYearsAgo = Math.floor(Date.now() / 1000) - 2 * 365 * 24 * 60 * 60;
  const body = `${GAME_FIELDS} where cover != null & artworks != null & first_release_date > ${twoYearsAgo} & total_rating_count > 50; sort total_rating_count desc; limit ${limit};`;
  const results = (await igdbRequest('games', body)).map(mapIgdbGame);

  popularCache = { expiresAt: Date.now() + POPULAR_CACHE_TTL, results };
  return results;
};

// ---------------------------------------------------------------------------
// Discover: the feeds to scroll through, one game per screen, each with a trailer.
// IGDB's own popularity rankings (popularity_primitives) choose and order them, so
// the games people care about come first, not the hundreds of tiny releases a week.
// ---------------------------------------------------------------------------

const POPULARITY = { visits: 1, wantToPlay: 2, mostWishlistedUpcoming: 10 }; // IGDB /popularity_types
const DAY_S = 24 * 60 * 60;
const DISCOVER_RANKED = 500; // how far down each ranking to look (IGDB's most per request)
const DISCOVER_TTL = 6 * 60 * 60 * 1000;
const discoverCache = new Map(); // feed -> { expiresAt, results }

const DISCOVER_FEEDS = {
  // Hot Now: out in the last 2 years (so not Minecraft or Roblox), most visited right
  // now. The newest big releases rise to the top by themselves (a separate New list was
  // nearly the same games).
  hot: {
    rankings: [POPULARITY.visits],
    window: (now) => `first_release_date > ${now - 730 * DAY_S} & first_release_date <= ${now}`,
    limit: 50,
  },
  // Upcoming: out in the next year, most wanted first (two rankings: the wishlist one
  // misses some giants, like GTA VI). Each card says when it's out, so it leads with the hype.
  upcoming: {
    rankings: [POPULARITY.mostWishlistedUpcoming, POPULARITY.wantToPlay],
    window: (now) => `first_release_date > ${now} & first_release_date < ${now + 365 * DAY_S}`,
    limit: 40,
  },
};
export const DISCOVER_FEED_NAMES = Object.keys(DISCOVER_FEEDS);

// Age ratings that mean adults only (IGDB /age_rating_categories ids): ESRB M and AO,
// PEGI 18, CERO Z, USK 18, GRAC 18+ and 19+, ClassInd 18, ACB R18+. Not ACB M: that's
// advice for 15 and up.
const MATURE_RATINGS = new Set([6, 7, 12, 17, 22, 26, 33, 38, 40]);
// The games' age ratings and their Steam app (IGDB external_games), on top of the usual
const DISCOVER_FIELDS = GAME_FIELDS.replace(/;\s*$/, ', age_ratings.rating_category, external_games.uid, external_games.external_game_source;');

// The game ids at the top of one of IGDB's popularity rankings, most popular first
const topOfRanking = async (type) =>
  (await igdbRequest('popularity_primitives', `fields game_id; where popularity_type = ${type}; sort value desc; limit ${DISCOVER_RANKED};`))
    .map((p) => p.game_id);

export const getDiscoverGames = async (feed) => {
  const cached = discoverCache.get(feed);
  if (cached && Date.now() < cached.expiresAt) return cached.results;

  const { rankings, window, limit } = DISCOVER_FEEDS[feed];
  // A game's place is its best one across the rankings (the top of each comes first)
  const rank = new Map();
  for (const ranking of await Promise.all(rankings.map(topOfRanking))) {
    ranking.forEach((id, i) => rank.set(id, Math.min(i, rank.get(id) ?? Infinity)));
  }
  const ids = [...rank.keys()];
  const now = Math.floor(Date.now() / 1000);
  // Main games, remakes and remasters, with a cover and a trailer to play
  const body = `${DISCOVER_FIELDS} where id = (${ids.join(',')}) & ${window(now)} & game_type = (0,8,9) & cover != null & videos != null; limit 500;`;
  const raw = ids.length ? await igdbRequest('games', body) : [];
  // Each game as usual, plus whether a rating board rates it adults only, and its
  // Steam app (where its trailers can come from without YouTube's ads)
  const results = raw
    .sort((a, b) => rank.get(a.id) - rank.get(b.id))
    .slice(0, limit)
    .map((game) => ({
      ...mapIgdbGame(game),
      mature: (game.age_ratings ?? []).some((rating) => MATURE_RATINGS.has(rating.rating_category)),
      steamAppId: Number((game.external_games ?? []).find((e) => e.external_game_source === STEAM_SOURCE)?.uid) || null,
    }));

  discoverCache.set(feed, { expiresAt: Date.now() + DISCOVER_TTL, results });
  return results;
};

// ---------------------------------------------------------------------------
// A game's family, for Play Next: "games like X" usually starts with X's own family
// ---------------------------------------------------------------------------

// The family's lists, as IGDB knows them:
//   series   the game's series (IGDB collections): sequels, prequels, spin-offs
//   studio   its developer's other games that share a genre AND a game mode with it, so
//            a studio's unrelated games stay out (FromSoftware's Hello Kitty game for an
//            Elden Ring fan); each comes with its themes, so the agent can tell a
//            different feel (Cyberpunk's science fiction vs The Witcher's fantasy)
//   similar  IGDB's own "similar games"
// Main games only (no DLC, bundles or collector's editions), out already, and not
// practically unknown: Play Next's check refuses games with fewer IGDB ratings anyway.
const FAMILY_GAME_TYPES = [0, 8, 9]; // main game, remake, remaster
const FAMILY_MIN_RATINGS = 10; // = Play Next's MIN_POPULARITY
const MAX_SERIES = 10;
const MAX_STUDIO = 8;
const MAX_SIMILAR = 10;
const FAMILY_FIELDS = `fields name, slug, first_release_date, cover.image_id, genres.name, platforms.name,
  game_modes.name, themes.name, involved_companies.developer, involved_companies.publisher,
  involved_companies.company.name, total_rating_count, hypes;`;
const familyCache = new Map(); // id -> { expiresAt, family }

const names = (list) => (list ?? []).map((item) => item.name);

// One family member: what Play Next's search results show, plus game modes and themes
const familyGame = (raw) => {
  const game = mapIgdbGame(raw);
  return {
    id: game.id,
    title: game.title,
    releaseDate: game.releaseDate,
    coverUrl: game.coverUrl,
    developer: game.developer,
    platforms: game.platforms,
    genres: game.genres,
    modes: names(raw.game_modes),
    themes: names(raw.themes),
    ratingCount: raw.total_rating_count ?? 0,
    hypes: raw.hypes ?? 0,
  };
};

const newestFirst = (a, b) => (b.releaseDate ?? 0) - (a.releaseDate ?? 0);
// The best-known `max` games (a long series keeps San Andreas, not GTA Advance), newest first
const bestKnown = (games, max) =>
  [...games].sort((a, b) => b.ratingCount - a.ratingCount).slice(0, max).sort(newestFirst);
const shares = (a, b) => a.some((item) => b.includes(item));

/**
 * A game's family: { game, series, studio, similar } (see above), or null if IGDB
 * doesn't know the game. Three IGDB requests: the game, its relatives, their lengths.
 */
export const getGameFamily = async (id) => {
  const cached = familyCache.get(id);
  if (cached && Date.now() < cached.expiresAt) return cached.family;

  const [raw] = await igdbRequest(
    'games',
    `fields name, genres.name, game_modes.name, themes.name, collections.games, similar_games,
      involved_companies.developer, involved_companies.porting, involved_companies.company.name,
      involved_companies.company.developed; where id = ${Number(id)};`
  );
  if (!raw) return null;

  // The studio that made it (not the ones that only ported it)
  const studios = (raw.involved_companies ?? []).filter((ic) => ic.developer && !ic.porting);
  const ids = {
    series: (raw.collections ?? []).flatMap((c) => c.games ?? []),
    studio: studios.flatMap((ic) => ic.company?.developed ?? []),
    similar: raw.similar_games ?? [],
  };
  const all = [...new Set(Object.values(ids).flat())].filter((other) => other !== raw.id);

  const now = Math.floor(Date.now() / 1000);
  const relatives = all.length
    ? await igdbRequest(
        'games',
        `${FAMILY_FIELDS} where id = (${all.join(',')}) & version_parent = null
          & game_type = (${FAMILY_GAME_TYPES.join(',')}) & first_release_date < ${now}
          & total_rating_count >= ${FAMILY_MIN_RATINGS}; limit 500;`
      )
    : [];
  const times = await getTimesToBeat(relatives.map((game) => game.id)).catch(() => new Map());
  const byId = new Map(
    relatives.map((game) => [game.id, { ...familyGame(game), timeToBeat: times.get(game.id) ?? null }])
  );
  const pick = (list) => [...new Set(list)].map((other) => byId.get(other)).filter(Boolean);

  const genres = names(raw.genres);
  const modes = names(raw.game_modes);
  const series = bestKnown(pick(ids.series), MAX_SERIES);
  const taken = new Set(series.map((game) => game.id));
  const studio = bestKnown(
    pick(ids.studio).filter(
      (game) => !taken.has(game.id) && shares(game.genres, genres) && shares(game.modes, modes)
    ),
    MAX_STUDIO
  );
  studio.forEach((game) => taken.add(game.id));
  // IGDB's order (most similar first), minus the games already listed above
  const similar = pick(ids.similar).filter((game) => !taken.has(game.id)).slice(0, MAX_SIMILAR);

  const family = {
    game: {
      id: raw.id,
      title: raw.name,
      developer: studios.map((ic) => ic.company?.name).filter(Boolean).join(', ') || null,
      genres,
      modes,
      themes: names(raw.themes),
    },
    series,
    studio,
    similar,
  };
  familyCache.set(id, { expiresAt: Date.now() + POPULAR_CACHE_TTL, family });
  return family;
};

// ---------------------------------------------------------------------------
// The daily Guess the game (lib/daily.js)
// ---------------------------------------------------------------------------

// The games a day's puzzle can be: the most rated games on IGDB (ones most players
// have at least heard of), main games, remakes and remasters, out already, with a
// cover and screenshots. Not erotic games (IGDB theme 42) or ones rated adults only
// (ESRB AO): their screenshots are shown to everyone. M-rated games stay in (most of
// the famous ones are), as they do on game pages.
const EROTIC_THEME = 42;
const ADULTS_ONLY_RATINGS = new Set([7]); // ESRB AO (IGDB /age_rating_categories)
// A rating board's warning about nudity, in any board's words ("Nudity", "Partial
// Nudity", "Nudez"): those games never come up (the user's call; a screenshot could show
// it). Sexual content alone doesn't count: it took out Breath of the Wild and Stardew
// Valley too.
const NUDITY = /nud/i;
const DAILY_POOL_FIELDS = GAME_FIELDS.replace(
  /;\s*$/,
  ', total_rating_count, game_type, remasters, age_ratings.rating_category, age_ratings.rating_content_descriptions.description, screenshots.width, screenshots.height, external_games.uid, external_games.external_game_source;'
);

// "https://en.wikipedia.org/wiki/Portal_2" → "Portal 2" (the daily quote finds the
// game's Wikiquote page through it, lib/dailyQuote.js)
const englishWikipediaTitle = (websites = []) => {
  const url = websites.find((site) => /^https?:\/\/en\.wikipedia\.org\/wiki\//.test(site.url ?? ''))?.url;
  if (!url) return null;
  try {
    return decodeURIComponent(url.split('/wiki/')[1].split('#')[0]).replace(/_/g, ' ');
  } catch {
    return null;
  }
};

/**
 * The candidates, most rated first: [{ game (our Game shape), shots (screenshot image
 * ids, landscape ones only), remasters (IGDB ids), isRemaster, wikipedia (its English
 * Wikipedia title or null), steamAppId (or null) }]. One IGDB request.
 */
export const getDailyPool = async () => {
  const now = Math.floor(Date.now() / 1000);
  const body = `${DAILY_POOL_FIELDS} where total_rating_count > 300 & cover != null & screenshots != null
    & version_parent = null & parent_game = null & game_type = (0,8,9) & first_release_date < ${now}
    & themes != (${EROTIC_THEME}); sort total_rating_count desc; limit 500;`;
  return (await igdbRequest('games', body))
    .filter((raw) => !(raw.age_ratings ?? []).some((rating) =>
      ADULTS_ONLY_RATINGS.has(rating.rating_category) ||
      (rating.rating_content_descriptions ?? []).some((d) => NUDITY.test(d.description ?? ''))))
    .map((raw) => ({
      game: mapIgdbGame(raw),
      shots: (raw.screenshots ?? []).filter((s) => s.image_id && s.width > s.height).map((s) => s.image_id),
      remasters: raw.remasters ?? [],
      isRemaster: raw.game_type === 9,
      wikipedia: englishWikipediaTitle(raw.websites),
      steamAppId: Number((raw.external_games ?? []).find((e) => e.external_game_source === STEAM_SOURCE)?.uid) || null,
    }));
};

// The games a remaster was made from (IGDB only links the other way: game.remasters)
export const getRemasterOriginals = async (id) =>
  (await igdbRequest('games', `fields id; where remasters = (${Number(id)}); limit 10;`)).map((g) => g.id);

// What a guess is compared with: its genres, year, studio and series. Cached a day
// (a game's facts don't change), so replaying a day's guesses costs no requests.
const FACTS_FIELDS = `fields name, cover.image_id, first_release_date, genres.name, collections, version_parent, parent_game, platforms.name,
  involved_companies.developer, involved_companies.porting, involved_companies.company.name;`;
const FACTS_TTL = 24 * 60 * 60 * 1000;
const MAX_FACTS = 2000; // a few hundred bytes each; the oldest goes first
const factsCache = new Map(); // id -> { expiresAt, facts }

const factsOf = (raw) => ({
  id: raw.id,
  title: raw.name,
  coverUrl: igdbImageUrl(raw.cover?.image_id, 't_cover_big'),
  year: raw.first_release_date ? new Date(raw.first_release_date * 1000).getUTCFullYear() : null,
  genres: (raw.genres ?? []).map((g) => g.name),
  // The studios that made it (not the ones that only ported it)
  developers: (raw.involved_companies ?? []).filter((ic) => ic.developer && !ic.porting).map((ic) => ic.company?.name).filter(Boolean),
  seriesIds: raw.collections ?? [],
  versionParent: raw.version_parent ?? null,
  parentGame: raw.parent_game ?? null, // an expansion's or add-on's main game
  platforms: (raw.platforms ?? []).map((p) => p.name),
});

/**
 * Map(id → { id, title, coverUrl, year, genres, developers, seriesIds, versionParent,
 * parentGame, platforms })
 * for up to 10 games in one request. A game IGDB doesn't know is missing from the map.
 */
export const getGuessFacts = async (ids) => {
  const wanted = [...new Set(ids.map(Number).filter((id) => Number.isSafeInteger(id) && id > 0))];
  const missing = wanted.filter((id) => !(Date.now() < factsCache.get(id)?.expiresAt));
  if (missing.length) {
    const rows = await igdbRequest('games', `${FACTS_FIELDS} where id = (${missing.join(',')}); limit ${missing.length};`);
    for (const raw of rows) {
      factsCache.delete(raw.id);
      factsCache.set(raw.id, { expiresAt: Date.now() + FACTS_TTL, facts: factsOf(raw) });
    }
    while (factsCache.size > MAX_FACTS) factsCache.delete(factsCache.keys().next().value);
  }
  return new Map(wanted.filter((id) => factsCache.has(id)).map((id) => [id, factsCache.get(id).facts]));
};
