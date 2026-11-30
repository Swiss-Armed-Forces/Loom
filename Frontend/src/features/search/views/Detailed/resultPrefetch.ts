/**
 * Which rows to have a preview ready for, ahead of the user reaching them.
 *
 * A row's preview is only fetched once the row is on screen, so scrolling
 * brings up cards with nothing in them yet. Fetching ahead of the viewport is
 * what makes the list read as continuous.
 *
 * Expressed in rows derived from the viewport rather than in pixels, so it
 * means the same at every spacing: 600px is three rows of a compact card and
 * one and a half of a full one.
 *
 * Pure, and kept apart from the hook, because jsdom has no layout engine and
 * these are the rules rather than the measurements.
 */

/** Which way the list is travelling; `null` before it has moved. */
export type ScrollDirection = "forward" | "backward" | null;

/** Viewports of lead kept in the direction of travel. */
export const LEAD_VIEWPORTS = 1.5;

/** Viewports kept warm behind the user, for a change of mind. */
export const TRAIL_VIEWPORTS = 0.5;

/**
 * Above this, speculation stops paying.
 *
 * Screenfuls a second, which is what "fast" means to the person scrolling: a
 * screen a second reads the same whether its rows are 40px or 400px. Rows a
 * second does not work — measured, an unhurried read of a dense list is 16
 * rows a second and a leisurely read of a loose one is 2, so a row threshold
 * switches the lead off exactly where the rows are shortest and most of them
 * are needed.
 *
 * Past this the rows are gone before a request for them could return, and
 * those requests queue ahead of the ones for the rows the user stops on — so
 * speculating through a fling does not merely waste calls, it slows the
 * landing.
 */
export const MAX_PREFETCH_VIEWPORTS_PER_SECOND = 1.5;

/**
 * Speculative preview requests allowed to be outstanding at once.
 *
 * The window says which rows are worth having; this says how fast to ask for
 * them. Firing a whole window at once makes the list worse rather than better:
 * the requests for rows being looked at go out alongside a dozen for rows not
 * reached yet, and all of them come back slower. Rows on screen are never
 * subject to this.
 *
 * Scaled by how many rows a screen holds, because that is how many are
 * consumed per screenful of scrolling: a flat cap that keeps a loose list
 * ahead leaves a dense one, where a screen is twenty rows rather than four,
 * permanently behind.
 */
const SPECULATIVE_IN_FLIGHT_BOUNDS = { min: 3, max: 8 } as const;

export const maxSpeculativeInFlight = (rows: number): number =>
    Math.min(
        SPECULATIVE_IN_FLIGHT_BOUNDS.max,
        Math.max(SPECULATIVE_IN_FLIGHT_BOUNDS.min, Math.ceil(rows / 3)),
    );

export interface VisibleRange {
    startIndex: number;
    endIndex: number;
}

export interface PrefetchWindowInput {
    /** The rows genuinely on screen, before overscan. */
    range: VisibleRange | null;
    /** Rows in the list. */
    count: number;
    /** How many rows a screenful holds, at the current spacing. */
    rowsPerViewport: number;
    direction: ScrollDirection;
    /**
     * Whether to speculate at all. False while the list is moving too fast for
     * it to pay, which narrows the window to what is actually on screen.
     */
    includeLead: boolean;
}

/**
 * The rows worth having a preview for, as an inclusive index range.
 *
 * `null` before the list has reported where it is — there is nothing to be
 * ahead of yet.
 */
export const prefetchWindow = ({
    range,
    count,
    rowsPerViewport,
    direction,
    includeLead,
}: PrefetchWindowInput): VisibleRange | null => {
    if (range === null || count <= 0) return null;

    const clamp = (index: number) => Math.min(count - 1, Math.max(0, index));
    if (!includeLead) {
        return {
            startIndex: clamp(range.startIndex),
            endIndex: clamp(range.endIndex),
        };
    }

    const rows = Math.max(1, rowsPerViewport);
    const lead = Math.ceil(LEAD_VIEWPORTS * rows);
    const trail = Math.ceil(TRAIL_VIEWPORTS * rows);
    // `null` reads as forward: down is where a list is read, and the first
    // scroll of a session should already be warm ahead of the user.
    const back = direction === "backward";

    return {
        startIndex: clamp(range.startIndex - (back ? lead : trail)),
        endIndex: clamp(range.endIndex + (back ? trail : lead)),
    };
};

/** How many rows a screenful holds, at the height rows currently have. */
export const rowsPerViewport = (
    viewportHeight: number,
    rowEstimate: number,
): number =>
    rowEstimate > 0 ? Math.max(1, Math.ceil(viewportHeight / rowEstimate)) : 1;

/**
 * How fast the list is moving, in screenfuls a second.
 *
 * `0` when no time has passed, so the first sample of a scroll never reads as
 * infinitely fast and suppresses the speculation it should be starting.
 */
export const scrollViewportsPerSecond = (
    deltaPx: number,
    deltaMs: number,
    viewportHeight: number,
): number => {
    if (deltaMs <= 0 || viewportHeight <= 0) return 0;
    return Math.abs(deltaPx) / viewportHeight / (deltaMs / 1000);
};

/**
 * The shortest stretch of scrolling a speed is read from.
 *
 * Two positions a frame apart say little about how fast the reader is moving.
 * A row settling on its measured height shifts the list by tens of pixels
 * while nothing moves on screen — the content above it grew by the same
 * amount — and over a single frame that reads as several screenfuls a second,
 * far enough over the threshold to switch the lead off. Over a stretch this
 * long the same shift is a fraction of a viewport, and what is left is the
 * reader.
 *
 * Long enough to dilute those corrections, short enough that a fling switches
 * the lead off within a tenth of a second of starting — sooner when it covers
 * `UNAMBIGUOUS_FLING_VIEWPORTS` before that.
 */
export const SCROLL_SPEED_SAMPLE_MS = 120;

/**
 * The longest stretch of scrolling that counts as one continuous movement.
 *
 * A movement that follows a pause longer than this began somewhere nobody
 * saw, so the distance from the position last recorded is not a speed anybody
 * scrolled at. It is charged this stretch instead, which is the slowest
 * reading the movement can honestly be given: a screenful jumped by a
 * PageDown or a scrollbar-track click still reads as the traversal it is,
 * while a nudge reads as a nudge.
 *
 * Two sample intervals, because a reading is only ever taken at the end of
 * one — a single interval would read a list being scrolled steadily as
 * stopped just before each new reading is due.
 */
export const SCROLL_IDLE_MS = 2 * SCROLL_SPEED_SAMPLE_MS;

/**
 * Movement that is a fling whatever stretch it was covered in.
 *
 * Half a screenful inside one sampling window is over four screenfuls a
 * second, and orders of magnitude more than the tens of pixels a measurement
 * correction moves. Reading it the moment it has happened rather than waiting
 * out `SCROLL_SPEED_SAMPLE_MS` is what keeps the fastest flings — the ones
 * whose speculation is most wasted — from spending their first frames at the
 * full lead.
 */
export const UNAMBIGUOUS_FLING_VIEWPORTS = 0.5;

/** A speed reading: where and when the stretch it was read from ended. */
export interface ScrollSpeedSample {
    /** Where the list was when this reading was taken, and where the next
     * stretch starts. */
    offset: number;
    /** When it was there. */
    at: number;
    /** Screenfuls a second over the stretch ending at `at`. */
    viewportsPerSecond: number;
}

export interface ScrollSpeedInput {
    /** The reading in hand, which this one is measured against. */
    previous: ScrollSpeedSample;
    /** Where the list is scrolled to now. */
    offset: number;
    /** Now. */
    at: number;
    /** Whether the list is still being scrolled, or has come to rest here. */
    isScrolling: boolean;
    viewportHeight: number;
}

/**
 * The speed reading to hold, given where the list has just been seen.
 *
 * Positions arrive more often than a speed can be read from them, so most of
 * them only confirm the reading in hand: the stretch a reading spans has a
 * floor, and the reading before it is kept until that much time has passed —
 * unless the stretch so far has already settled the matter either way.
 */
export const sampleScrollSpeed = ({
    previous,
    offset,
    at,
    isScrolling,
    viewportHeight,
}: ScrollSpeedInput): ScrollSpeedSample => {
    // Standing still is not slow scrolling: the speed the list came to rest
    // at is not the speed it is sitting at, and a list nobody is touching
    // reports nothing further to say so.
    if (!isScrolling) return { offset, at, viewportsPerSecond: 0 };

    const elapsed = at - previous.at;
    const moved = offset - previous.offset;
    // Two positions reported in the same millisecond are one position.
    if (elapsed <= 0) return previous;

    const viewportsPerSecond = scrollViewportsPerSecond(
        moved,
        Math.min(elapsed, SCROLL_IDLE_MS),
        viewportHeight,
    );
    // Movement a measurement correction cannot account for is the fling it
    // looks like, and the frames spent waiting the window out are the ones
    // its speculation is most wasted in.
    const unmistakable =
        Math.abs(moved) > viewportHeight * UNAMBIGUOUS_FLING_VIEWPORTS;
    // The reading in hand says the list is moving too fast to speculate
    // through and the stretch since says it is not, so it has stopped
    // describing this list. The offset alone cannot tell a gesture from a
    // jump the app wrote — a `scrollToIndex`, or the correction after a row
    // settles on its measured height — and a jump read as a fling would
    // otherwise keep the lead switched off for the rest of the window, over
    // the settle at the landing site, where no row has a preview yet.
    const contradicted =
        previous.viewportsPerSecond > MAX_PREFETCH_VIEWPORTS_PER_SECOND &&
        viewportsPerSecond <= MAX_PREFETCH_VIEWPORTS_PER_SECOND;
    if (elapsed < SCROLL_SPEED_SAMPLE_MS && !unmistakable && !contradicted) {
        return previous;
    }
    return { offset, at, viewportsPerSecond };
};

/**
 * How fast the list is moving now, from the reading last taken.
 *
 * The backstop for a list that stops without saying so: the sampler zeroes
 * the speed on the report that the scroller has come to rest, and this covers
 * the case where that report never arrives.
 */
export const scrollSpeedAt = (
    sample: ScrollSpeedSample,
    now: number,
): number => (now - sample.at > SCROLL_IDLE_MS ? 0 : sample.viewportsPerSecond);

export interface PrefetchAdmission {
    /** Whether the row is one the user can already see. */
    onScreen: boolean;
    /** Speculative requests still outstanding. */
    inFlight: number;
    /** From `maxSpeculativeInFlight`, for how dense the list currently is. */
    maxInFlight: number;
}

/**
 * Whether to ask for this row's preview now.
 *
 * A row on screen is never held back — a visible card with nothing in it is
 * the thing this exists to prevent, and it is also the request most worth
 * making. Everything else waits its turn, because the requests all share one
 * API: measured, firing a whole window at once makes the list worse than not
 * prefetching at all.
 */
export const admitForPrefetch = ({
    onScreen,
    inFlight,
    maxInFlight,
}: PrefetchAdmission): boolean => onScreen || inFlight < maxInFlight;

/**
 * Rows either side of the highlight whose thumbnail is warmed regardless.
 *
 * When thumbnails are off, the highlighted card is the only one that shows
 * one — so the image is first asked for at the moment of highlighting, and
 * measured, arrives 150-330ms later. Walking the list with the arrow keys
 * says where the highlight is going, which is enough to have it already.
 */
export const THUMBNAIL_NEIGHBOURS = 2;

export interface ThumbnailWarmInput {
    /** The rows worth having a preview for. */
    window: VisibleRange | null;
    /** Where the highlight is, or -1. */
    highlightedIndex: number;
    /** Whether every card shows a thumbnail, or only the highlighted one. */
    thumbnailsShownOnEveryCard: boolean;
    count: number;
}

/**
 * Which rows' thumbnail images are worth fetching ahead of being shown.
 *
 * With thumbnails on every card, that is the prefetch window: the image is
 * part of the card the user is scrolling towards. With them off, the window
 * is irrelevant — none of those cards will draw one — and the only rows that
 * will are the ones the highlight is about to reach.
 */
export const thumbnailWarmRange = ({
    window,
    highlightedIndex,
    thumbnailsShownOnEveryCard,
    count,
}: ThumbnailWarmInput): VisibleRange | null => {
    if (count <= 0) return null;
    if (thumbnailsShownOnEveryCard) return window;
    if (highlightedIndex < 0) return null;
    return {
        startIndex: Math.max(0, highlightedIndex - THUMBNAIL_NEIGHBOURS),
        endIndex: Math.min(count - 1, highlightedIndex + THUMBNAIL_NEIGHBOURS),
    };
};
