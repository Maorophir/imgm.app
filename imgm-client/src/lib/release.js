/**
 * release — is a game out yet? A game whose release date is still ahead can't be
 * reviewed yet (the server refuses a new review too, reviewsController saveReview), so
 * pages offer "Out 19 Nov 2026" and Add to Backlog instead of a review quest.
 *
 * A game with no release date isn't out either: it's one just revealed (The Lord of the
 * Rings: Legolas). Early access games have a date: the server falls back on their first
 * playable release when IGDB has no official one (igdbService releaseDateOf).
 */

// True when the release date is still in the future, or the game has none (null). A
// list that doesn't send dates at all (undefined) counts as out, so a missing field
// never hides a Rate button.
export const isUnreleased = (releaseDate) =>
  releaseDate === null || (Boolean(releaseDate) && new Date(releaseDate).getTime() > Date.now());

// "Out 19 Nov 2026", for a game that isn't out yet ("Date TBA" with no date).
// IGDB dates are midnight UTC, so the date is read in UTC: in the visitor's own time zone
// the Americas would see the day before.
export const releaseLabel = (releaseDate) =>
  releaseDate
    ? `Out ${new Date(releaseDate).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })}`
    : 'Date TBA';
