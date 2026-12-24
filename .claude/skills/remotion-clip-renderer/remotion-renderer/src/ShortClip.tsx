import React from 'react';
import {AbsoluteFill, staticFile, useCurrentFrame, useVideoConfig} from 'remotion';
import {ActivePop} from './captions/ActivePop';
import {HighlightBox} from './captions/HighlightBox';
import {WordPop} from './captions/WordPop';
import {DEFAULT_HIGHLIGHT, type Anchor} from './captions/style';
import {BlurBg, SplitScreen, TalkingHead} from './Layouts';
import {boxAt, segmentAt} from './tracking';
import type {ShortClipProps} from './types';

export const ShortClip: React.FC<ShortClipProps> = ({
	videoPath,
	trackingData,
	words,
	captionStyle,
	highlightColor,
}) => {
	const frame = useCurrentFrame();
	const {fps} = useVideoConfig();
	const t = frame / fps;
	const source = {
		src: staticFile(videoPath),
		width: trackingData.source.width,
		height: trackingData.source.height,
	};
	const segment = segmentAt(trackingData, t);
	const crop = boxAt(trackingData.samples, t, 'crop');
	const content = boxAt(trackingData.samples, t, 'content');

	let layout: React.ReactNode;
	let anchor: Anchor = 'bottom';
	if (segment.mode === 'split-screen' && segment.top_crop && content) {
		layout = <SplitScreen source={source} topCrop={segment.top_crop} content={content} />;
		anchor = 'seam';
	} else if (segment.mode === 'talking-head' && crop) {
		layout = <TalkingHead source={source} crop={crop} />;
	} else {
		layout = <BlurBg source={source} />;
	}

	const highlight = highlightColor ?? DEFAULT_HIGHLIGHT;
	const captionProps = {words, anchor, highlight};
	return (
		<AbsoluteFill style={{backgroundColor: 'black'}}>
			{layout}
			{captionStyle === 'active-pop' && <ActivePop {...captionProps} />}
			{captionStyle === 'highlight-box' && <HighlightBox {...captionProps} />}
			{captionStyle === 'word-pop' && <WordPop {...captionProps} />}
		</AbsoluteFill>
	);
};
