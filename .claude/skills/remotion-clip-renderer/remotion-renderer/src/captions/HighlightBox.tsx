import React, {useMemo} from 'react';
import {interpolate, spring, useCurrentFrame, useVideoConfig} from 'remotion';
import type {Caption} from '@remotion/captions';
import {measureText} from '@remotion/layout-utils';
import {activeIndex, buildPages, msToFrame, pageAt, type Page} from './paging';
import {anchorStyle, CAPTION_MAX_W, FONT_FAMILY, FONT_WEIGHT, outlined, type Anchor} from './style';

const BASE_SIZE = 86;
const GAP_EM = 0.34;
const PAD_X_EM = 0.24;
const LINE_EM = 1.3;

type Layout = {fontSize: number; width: number; xs: number[]; widths: number[]};

/** One line per page: measure each word, shrink the line to fit, and place the words. */
const layoutPage = (page: Page): Layout => {
	const measure = (size: number) =>
		page.tokens.map(
			(t) =>
				measureText({
					text: t.text,
					fontFamily: FONT_FAMILY,
					fontSize: size,
					fontWeight: String(FONT_WEIGHT),
				}).width,
		);
	const padX = BASE_SIZE * PAD_X_EM;
	let widths = measure(BASE_SIZE);
	const natural =
		widths.reduce((a, b) => a + b, 0) + BASE_SIZE * GAP_EM * (widths.length - 1) + 2 * padX;
	const fontSize = natural > CAPTION_MAX_W ? Math.floor((BASE_SIZE * CAPTION_MAX_W) / natural) : BASE_SIZE;
	if (fontSize !== BASE_SIZE) {
		widths = measure(fontSize);
	}
	const gap = fontSize * GAP_EM;
	const pad = fontSize * PAD_X_EM;
	const xs: number[] = [];
	let x = pad;
	for (const w of widths) {
		xs.push(x);
		x += w + gap;
	}
	return {fontSize, width: x - gap + pad, xs, widths};
};

/** A rounded pill slides behind the spoken word. */
export const HighlightBox: React.FC<{words: Caption[]; anchor: Anchor; highlight: string}> = ({
	words,
	anchor,
	highlight,
}) => {
	const frame = useCurrentFrame();
	const {fps} = useVideoConfig();
	// One line only, so pages are shorter than active-pop's to keep the text big.
	const pages = useMemo(() => buildPages(words, 3, 16), [words]);
	const ms = (frame / fps) * 1000;
	const page = pageAt(pages, ms);
	const layout = useMemo(() => (page ? layoutPage(page) : null), [page]);
	if (!page || !layout) {
		return null;
	}
	const active = activeIndex(page, ms);
	const prev = Math.max(active - 1, 0);
	const move = spring({
		frame: frame - msToFrame(page.tokens[active].fromMs, fps),
		fps,
		config: {damping: 16, stiffness: 300, mass: 0.7},
	});
	const {fontSize, xs, widths} = layout;
	const pad = fontSize * PAD_X_EM;
	const lineH = fontSize * LINE_EM;
	const pillX = interpolate(move, [0, 1], [xs[prev] - pad, xs[active] - pad]);
	const pillW = interpolate(move, [0, 1], [widths[prev] + 2 * pad, widths[active] + 2 * pad]);
	const enter = spring({
		frame: frame - msToFrame(page.startMs, fps),
		fps,
		config: {damping: 14, stiffness: 240},
		durationInFrames: 8,
	});
	return (
		<div style={anchorStyle(anchor)}>
			<div
				style={{
					position: 'relative',
					width: layout.width,
					height: lineH,
					fontFamily: FONT_FAMILY,
					fontWeight: FONT_WEIGHT,
					fontSize,
					lineHeight: `${lineH}px`,
					transform: `scale(${interpolate(enter, [0, 1], [0.85, 1])})`,
					opacity: enter,
				}}
			>
				<div
					style={{
						position: 'absolute',
						left: pillX,
						top: lineH * 0.04,
						width: pillW,
						height: lineH * 0.92,
						borderRadius: lineH * 0.3,
						backgroundColor: highlight,
						boxShadow: '0 8px 0 rgba(0,0,0,0.45)',
					}}
				/>
				{page.tokens.map((token, i) => {
					const onPill = i === active && move > 0.5;
					return (
						<span
							key={`${token.fromMs}-${i}`}
							style={{
								position: 'absolute',
								left: xs[i],
								top: 0,
								whiteSpace: 'nowrap',
								...(onPill
									? {color: '#111111', WebkitTextStroke: '0px transparent', textShadow: 'none'}
									: outlined(12)),
							}}
						>
							{token.text}
						</span>
					);
				})}
			</div>
		</div>
	);
};
