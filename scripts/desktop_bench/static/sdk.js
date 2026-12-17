import { React } from './vendor.js';
// Stand-in for @hermes/plugin-sdk's Button: a plain <button> (the real one is a styled button; render cost comparable).
export function Button(props) { return React.createElement('button', props); }
