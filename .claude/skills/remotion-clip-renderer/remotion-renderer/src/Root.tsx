import React from 'react';
import {Composition, type CalculateMetadataFunction} from 'remotion';
import {ShortClip} from './ShortClip';
import {FPS, HEIGHT, WIDTH, type ShortClipProps} from './types';

const calculateMetadata: CalculateMetadataFunction<ShortClipProps> = ({props}) => ({
	durationInFrames: Math.max(1, Math.round(props.durationSec * FPS)),
	fps: FPS,
	width: WIDTH,
	height: HEIGHT,
});

// Studio preview only: the skill always passes real props.
const defaultProps: ShortClipProps = {
	videoPath: 'clip.mp4',
	durationSec: 5,
	captionStyle: 'active-pop',
	trackingData: {
		source: {width: 1280, height: 720, fps: 30},
		duration_sec: 5,
		segments: [{start_sec: 0, end_sec: 5, mode: 'blur-bg'}],
		samples: [],
	},
	words: [
		{text: 'Wait,', startMs: 0, endMs: 400, timestampMs: 200, confidence: 1},
		{text: ' did', startMs: 400, endMs: 600, timestampMs: 500, confidence: 1},
		{text: ' that', startMs: 600, endMs: 800, timestampMs: 700, confidence: 1},
		{text: ' just', startMs: 800, endMs: 1000, timestampMs: 900, confidence: 1},
		{text: ' work?', startMs: 1000, endMs: 1500, timestampMs: 1250, confidence: 1},
	],
};

export const RemotionRoot: React.FC = () => (
	<Composition
		id="ShortClip"
		component={ShortClip}
		width={WIDTH}
		height={HEIGHT}
		fps={FPS}
		durationInFrames={150}
		defaultProps={defaultProps}
		calculateMetadata={calculateMetadata}
	/>
);
