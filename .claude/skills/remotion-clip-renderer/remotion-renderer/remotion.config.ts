import {Config} from '@remotion/cli/config';

// Used by `npm run studio`. Renders from the skill go through render.mjs.
Config.setVideoImageFormat('jpeg');
Config.setJpegQuality(92);
