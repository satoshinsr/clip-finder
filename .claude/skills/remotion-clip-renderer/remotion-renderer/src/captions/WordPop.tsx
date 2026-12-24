import React, {useMemo} from 'react';
import {interpolate, spring, useCurrentFrame, useVideoConfig} from 'remotion';
import type {Caption} from '@remotion/captions';
import {measureText} from '@remotion/layout-utils';
import {msToFrame} from './paging';
import {anchorStyle, CAPTION_MAX_W, FONT_FAMILY, FONT_WEIGHT, outlined, type Anchor} from './style';

const BASE_SIZE = 150;
/** A word stays up this long after it ends, unless the next word starts first. */
const HOLD_MS = 400;

type Word = {text: string; fromMs: number; toMs: number};

/** Words that carry the energy get the highlight colour. */
const isLoud = (text: string) => /[!?$%]|\d/.test(text) || text.length >= 7;

/** One punchy word at a time, slammed in on a spring. */
export const WordPop: React.FC<{words: Caption[]; anchor: Anchor; highlight: string}> = ({
	words,
	anchor,
	highlight,
}) => {
	const frame = useCurrentFrame();
	const {fps} = useVideoConfig();
	const list: Word[] = useMemo(
		() =>
			words
				.map((w) => ({text: w.text.trim().toUpperCase(), fromMs: w.startMs, toMs: w.endMs}))
				.filter((w) => w.text.length > 0),
		[words],
	);
	const ms = (frame / fps) * 1000;
	let index = -1;
	for (let i = 0; i < list.length; i++) {
		if (list[i].fromMs <= ms) {
			index = i;
		}
	}
	if (index < 0) {
		return null;
	}
	const word = list[index];
	const next = list[index + 1];
	const until = Math.min(word.toMs + HOLD_MS, next ? next.fromMs : Infinity);
	if (ms >= until) {
		return null;
	}
	const width = measureText({
		text: word.text,
		fontFamily: FONT_FAMILY,
		fontSize: BASE_SIZE,
		fontWeight: String(FONT_WEIGHT),
	}).width;
	const fontSize = width > CAPTION_MAX_W ? Math.floor((BASE_SIZE * CAPTION_MAX_W) / width) : BASE_SIZE;
	const pop = spring({
		frame: frame - msToFrame(word.fromMs, fps),
		fps,
		config: {damping: 8, stiffness: 320, mass: 0.55},
	});
	const tilt = index % 2 === 0 ? -3 : 3;
	return (
		<div style={anchorStyle(anchor)}>
			<span
				style={{
					...outlined(18),
					display: 'inline-block',
					fontFamily: FONT_FAMILY,
					fontWeight: FONT_WEIGHT,
					fontSize,
					lineHeight: 1.05,
					whiteSpace: 'nowrap',
					color: isLoud(word.text) ? highlight : 'white',
					transformOrigin: 'center bottom',
					transform: `rotate(${interpolate(pop, [0, 1], [0, tilt])}deg) scale(${interpolate(
						pop,
						[0, 1],
						[0.45, 1],
					)})`,
				}}
			>
				{word.text}
			</span>
		</div>
	);
};
