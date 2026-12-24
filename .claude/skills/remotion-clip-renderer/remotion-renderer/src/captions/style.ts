import type React from 'react';
import {HEIGHT, TOP_PANEL_H, WIDTH} from '../types';

export const FONT_FAMILY = '"Arial Black", "Arial", sans-serif';
export const FONT_WEIGHT = 900;
export const DEFAULT_HIGHLIGHT = '#FFE600';

/**
 * Shorts UI safe zone. The title, channel row and music ticker cover the bottom
 * ~470 px, and the like/comment/share column covers the right edge from about
 * y=900 down, so captions stay above y=1450 with a wider right margin.
 */
export const SAFE_BOTTOM = 1450;
/** Captions are anchored this high, leaving room for the pop animations to overshoot. */
export const CAPTION_BOTTOM = 1390;
export const SAFE_LEFT = 110;
export const SAFE_RIGHT = 170;
export const CAPTION_MAX_W = WIDTH - SAFE_LEFT - SAFE_RIGHT;

export type Anchor = 'bottom' | 'seam';

/** Where the caption block sits: above the safe line, or on the split-screen seam. */
export const anchorStyle = (anchor: Anchor): React.CSSProperties =>
	anchor === 'seam'
		? {
				position: 'absolute',
				left: SAFE_LEFT,
				width: CAPTION_MAX_W,
				top: TOP_PANEL_H,
				transform: 'translateY(-50%)',
				display: 'flex',
				justifyContent: 'center',
			}
		: {
				position: 'absolute',
				left: SAFE_LEFT,
				width: CAPTION_MAX_W,
				bottom: HEIGHT - CAPTION_BOTTOM,
				display: 'flex',
				justifyContent: 'center',
				alignItems: 'flex-end',
			};

export const outlined = (strokePx: number): React.CSSProperties => ({
	color: 'white',
	WebkitTextStroke: `${strokePx}px black`,
	paintOrder: 'stroke fill',
	textShadow: '0 6px 0 rgba(0,0,0,0.6), 0 0 22px rgba(0,0,0,0.45)',
});
