import React, {useMemo} from 'react';
import {interpolate, spring, useCurrentFrame, useVideoConfig} from 'remotion';
import type {Caption} from '@remotion/captions';
import {activeIndex, buildPages, msToFrame, pageAt} from './paging';
import {anchorStyle, FONT_FAMILY, FONT_WEIGHT, outlined, type Anchor} from './style';

const FONT_SIZE = 92;

/** The whole short phrase is visible; the spoken word pops on a spring in the highlight colour. */
export const ActivePop: React.FC<{words: Caption[]; anchor: Anchor; highlight: string}> = ({
	words,
	anchor,
	highlight,
}) => {
	const frame = useCurrentFrame();
	const {fps} = useVideoConfig();
	const pages = useMemo(() => buildPages(words, 3, 20), [words]);
	const ms = (frame / fps) * 1000;
	const page = pageAt(pages, ms);
	if (!page) {
		return null;
	}
	const active = activeIndex(page, ms);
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
					display: 'flex',
					flexWrap: 'wrap',
					justifyContent: 'center',
					alignItems: 'center',
					columnGap: 32,
					rowGap: 4,
					fontFamily: FONT_FAMILY,
					fontWeight: FONT_WEIGHT,
					fontSize: FONT_SIZE,
					lineHeight: 1.12,
					textAlign: 'center',
					transform: `scale(${interpolate(enter, [0, 1], [0.82, 1])})`,
					opacity: interpolate(enter, [0, 1], [0, 1]),
				}}
			>
				{page.tokens.map((token, i) => {
					const isActive = i === active;
					const pop = spring({
						frame: frame - msToFrame(token.fromMs, fps),
						fps,
						config: {damping: 9, stiffness: 280, mass: 0.6},
					});
					const scale = isActive ? interpolate(pop, [0, 1], [1, 1.1]) : 1;
					const lift = isActive ? interpolate(pop, [0, 1], [0, -8]) : 0;
					return (
						<span
							key={`${token.fromMs}-${i}`}
							style={{
								...outlined(14),
								display: 'inline-block',
								color: isActive ? highlight : 'white',
								transform: `translateY(${lift}px) scale(${scale})`,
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
