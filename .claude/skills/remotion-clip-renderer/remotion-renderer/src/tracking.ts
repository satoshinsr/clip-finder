import type {Box, TrackingData, TrackingSample, TrackingSegment} from './types';

export const segmentAt = (tracking: TrackingData, t: number): TrackingSegment => {
	const {segments} = tracking;
	if (segments.length === 0) {
		return {start_sec: 0, end_sec: tracking.duration_sec, mode: 'blur-bg'};
	}
	for (const seg of segments) {
		if (t >= seg.start_sec && t < seg.end_sec) {
			return seg;
		}
	}
	return t < segments[0].start_sec ? segments[0] : segments[segments.length - 1];
};

const lerpBox = (a: Box, b: Box, f: number): Box =>
	[0, 1, 2, 3].map((i) => a[i] + (b[i] - a[i]) * f) as Box;

/**
 * The tracker samples every few frames and smooths the result; this interpolates
 * linearly between samples so the virtual camera moves on every output frame.
 */
export const boxAt = (
	samples: TrackingSample[],
	t: number,
	key: 'crop' | 'content',
): Box | null => {
	const usable = samples.filter((s) => s[key] !== null);
	if (usable.length === 0) {
		return null;
	}
	if (t <= usable[0].t) {
		return usable[0][key] as Box;
	}
	const last = usable[usable.length - 1];
	if (t >= last.t) {
		return last[key] as Box;
	}
	let lo = 0;
	let hi = usable.length - 1;
	while (hi - lo > 1) {
		const mid = (lo + hi) >> 1;
		if (usable[mid].t <= t) {
			lo = mid;
		} else {
			hi = mid;
		}
	}
	const a = usable[lo];
	const b = usable[hi];
	const f = (t - a.t) / Math.max(b.t - a.t, 1e-6);
	return lerpBox(a[key] as Box, b[key] as Box, f);
};
