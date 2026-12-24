import type {Caption} from '@remotion/captions';

export const WIDTH = 1080;
export const HEIGHT = 1920;
export const FPS = 30;
/** The top facecam panel in split-screen: 35% of the frame. */
export const TOP_PANEL_H = Math.round(HEIGHT * 0.35);

/** [x, y, w, h] in source pixels. */
export type Box = [number, number, number, number];

export type LayoutMode = 'talking-head' | 'split-screen' | 'blur-bg';
export type CaptionStyle = 'active-pop' | 'highlight-box' | 'word-pop' | 'none';

export type TrackingSegment = {
	start_sec: number;
	end_sec: number;
	mode: LayoutMode;
	facecam_box?: Box | null;
	top_crop?: Box | null;
};

export type TrackingSample = {
	t: number;
	face: [number, number, number, number, number] | null;
	class: string;
	crop: Box;
	content: Box | null;
};

/** The subset of outputs/clips/<video_id>/.tracking/<clip_id>.json the composition reads. */
export type TrackingData = {
	source: {width: number; height: number; fps: number};
	duration_sec: number;
	segments: TrackingSegment[];
	samples: TrackingSample[];
};

export type ShortClipProps = {
	/** File name inside the bundle's public folder, e.g. "4qVX569tZWI_00376-00406/clip.mp4". */
	videoPath: string;
	durationSec: number;
	trackingData: TrackingData;
	/** Clip-relative word timings in @remotion/captions format. */
	words: Caption[];
	captionStyle: CaptionStyle;
	highlightColor?: string;
};
