import React from 'react';
import {AbsoluteFill, OffthreadVideo} from 'remotion';
import type {Box} from './types';
import {HEIGHT, TOP_PANEL_H, WIDTH} from './types';

type Source = {src: string; width: number; height: number};

/** Shows the `crop` region of the source filling a panel of panelW x panelH. */
const CroppedVideo: React.FC<{
	source: Source;
	crop: Box;
	panelW: number;
	panelH: number;
	top?: number;
}> = ({source, crop, panelW, panelH, top = 0}) => {
	const [cx, cy, cw, ch] = crop;
	const scale = Math.max(panelW / cw, panelH / ch);
	// Centre the crop if its aspect is a hair off the panel's.
	const offsetX = (panelW - cw * scale) / 2;
	const offsetY = (panelH - ch * scale) / 2;
	return (
		<div
			style={{
				position: 'absolute',
				left: 0,
				top,
				width: panelW,
				height: panelH,
				overflow: 'hidden',
			}}
		>
			<OffthreadVideo
				src={source.src}
				muted
				style={{
					position: 'absolute',
					left: offsetX - cx * scale,
					top: offsetY - cy * scale,
					width: source.width * scale,
					height: source.height * scale,
					maxWidth: 'none',
				}}
			/>
		</div>
	);
};

export const TalkingHead: React.FC<{source: Source; crop: Box}> = ({source, crop}) => (
	<AbsoluteFill style={{backgroundColor: 'black'}}>
		<CroppedVideo source={source} crop={crop} panelW={WIDTH} panelH={HEIGHT} />
	</AbsoluteFill>
);

const DIVIDER = 6;

export const SplitScreen: React.FC<{source: Source; topCrop: Box; content: Box}> = ({
	source,
	topCrop,
	content,
}) => (
	<AbsoluteFill style={{backgroundColor: 'black'}}>
		<CroppedVideo
			source={source}
			crop={content}
			panelW={WIDTH}
			panelH={HEIGHT - TOP_PANEL_H}
			top={TOP_PANEL_H}
		/>
		<CroppedVideo source={source} crop={topCrop} panelW={WIDTH} panelH={TOP_PANEL_H} />
		<div
			style={{
				position: 'absolute',
				left: 0,
				top: TOP_PANEL_H - DIVIDER / 2,
				width: WIDTH,
				height: DIVIDER,
				backgroundColor: 'rgba(0,0,0,0.85)',
			}}
		/>
	</AbsoluteFill>
);

/** Lift the sharp picture so captions sit below it, as auto-clip-exporter does. */
const BLUR_FG_LIFT = 120;
const BLUR_SHRINK = 4;

export const BlurBg: React.FC<{source: Source}> = ({source}) => {
	const fgH = Math.min(HEIGHT, (source.height * WIDTH) / source.width);
	const fgTop = Math.max((HEIGHT - fgH) / 2 - BLUR_FG_LIFT, 0);
	return (
		<AbsoluteFill style={{backgroundColor: 'black', overflow: 'hidden'}}>
			{/* Blur a quarter-size copy and scale it up: same look, far cheaper. */}
			<div
				style={{
					position: 'absolute',
					left: 0,
					top: 0,
					width: WIDTH / BLUR_SHRINK,
					height: HEIGHT / BLUR_SHRINK,
					transform: `scale(${BLUR_SHRINK})`,
					transformOrigin: 'top left',
					filter: 'blur(10px) brightness(0.72) saturate(1.1)',
				}}
			>
				<OffthreadVideo
					src={source.src}
					muted
					// Oversized so the blur does not pull in dark edges.
					style={{
						position: 'absolute',
						left: '-8%',
						top: '-8%',
						width: '116%',
						height: '116%',
						objectFit: 'cover',
					}}
				/>
			</div>
			<OffthreadVideo
				src={source.src}
				muted
				style={{position: 'absolute', left: 0, top: fgTop, width: WIDTH, height: fgH}}
			/>
		</AbsoluteFill>
	);
};
