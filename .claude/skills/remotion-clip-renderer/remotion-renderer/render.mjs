// Renders ShortClip jobs written by scripts/render_clips.py.
// Usage: node render.mjs <jobs.json>
// jobs.json: {publicDir, bundleDir, concurrency, jobs: [{id, propsPath, output}]}
// The video is rendered silent; render_clips.py muxes in the loudness-normalised audio.

import {bundle} from '@remotion/bundler';
import {ensureBrowser, renderMedia, selectComposition} from '@remotion/renderer';
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));

const main = async () => {
	const jobsPath = process.argv[2];
	if (!jobsPath) {
		console.error('Usage: node render.mjs <jobs.json>');
		return 2;
	}
	const spec = JSON.parse(await readFile(jobsPath, 'utf8'));

	console.log('Checking Chrome Headless Shell (downloaded once, about 131 MB)...');
	await ensureBrowser();

	console.log('Bundling the Remotion project...');
	const serveUrl = await bundle({
		entryPoint: path.join(here, 'src', 'index.ts'),
		publicDir: spec.publicDir,
		outDir: spec.bundleDir,
	});

	for (const [n, job] of spec.jobs.entries()) {
		const inputProps = JSON.parse(await readFile(job.propsPath, 'utf8'));
		const composition = await selectComposition({serveUrl, id: 'ShortClip', inputProps});
		console.log(
			`Rendering ${n + 1}/${spec.jobs.length}: ${job.id} (${composition.durationInFrames} frames)`,
		);
		let lastShown = -1;
		await renderMedia({
			composition,
			serveUrl,
			inputProps,
			codec: 'h264',
			outputLocation: job.output,
			muted: true,
			crf: 18,
			pixelFormat: 'yuv420p',
			colorSpace: 'bt709',
			imageFormat: 'jpeg',
			jpegQuality: 92,
			concurrency: spec.concurrency ?? null,
			overwrite: true,
			onProgress: ({progress}) => {
				const tenth = Math.floor(progress * 10);
				if (tenth > lastShown) {
					lastShown = tenth;
					console.log(`  ${tenth * 10}%`);
				}
			},
		});
	}
	return 0;
};

main().then(
	(code) => process.exit(code),
	(err) => {
		console.error(err?.stack ?? String(err));
		process.exit(1);
	},
);
