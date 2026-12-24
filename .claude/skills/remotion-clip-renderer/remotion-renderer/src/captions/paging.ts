import {createTikTokStyleCaptions, type Caption} from '@remotion/captions';

export type Token = {text: string; fromMs: number; toMs: number};
export type Page = {startMs: number; endMs: number; tokens: Token[]};

/** A pause this long starts a new page. */
const GAP_MS = 500;
/** How long a page stays after its last word, unless the next page starts first. */
const HOLD_MS = 600;
/** Words closer together than this are grouped by @remotion/captions before splitting. */
const COMBINE_MS = 1200;

const endsPhrase = (text: string) => /[.!?,;:]$/.test(text);

/**
 * Pages of a few words each. @remotion/captions groups the words by time; long
 * groups are then split so a page never runs past maxWords or maxChars.
 */
export const buildPages = (words: Caption[], maxWords: number, maxChars: number): Page[] => {
	const {pages} = createTikTokStyleCaptions({
		captions: words,
		combineTokensWithinMilliseconds: COMBINE_MS,
	});
	const groups: Token[][] = [];
	for (const page of pages) {
		let current: Token[] = [];
		for (const token of page.tokens) {
			const text = token.text.trim().toUpperCase();
			if (!text) {
				continue;
			}
			const next: Token = {text, fromMs: token.fromMs, toMs: token.toMs};
			const last = current[current.length - 1];
			const joined = [...current, next].map((t) => t.text).join(' ');
			if (
				last &&
				(current.length >= maxWords ||
					joined.length > maxChars ||
					endsPhrase(last.text) ||
					next.fromMs - last.toMs > GAP_MS)
			) {
				groups.push(current);
				current = [];
			}
			current.push(next);
		}
		if (current.length > 0) {
			groups.push(current);
		}
	}
	return groups.map((tokens, i) => {
		const lastToken = tokens[tokens.length - 1];
		const following = groups[i + 1];
		let endMs = lastToken.toMs + HOLD_MS;
		if (following) {
			endMs = Math.min(endMs, following[0].fromMs);
		}
		return {startMs: tokens[0].fromMs, endMs: Math.max(endMs, lastToken.toMs), tokens};
	});
};

export const pageAt = (pages: Page[], ms: number): Page | null =>
	pages.find((p) => ms >= p.startMs && ms < p.endMs) ?? null;

/** Index of the word being spoken: the last one that has started. */
export const activeIndex = (page: Page, ms: number): number => {
	let index = 0;
	page.tokens.forEach((t, i) => {
		if (t.fromMs <= ms) {
			index = i;
		}
	});
	return index;
};

export const msToFrame = (ms: number, fps: number) => Math.round((ms / 1000) * fps);
