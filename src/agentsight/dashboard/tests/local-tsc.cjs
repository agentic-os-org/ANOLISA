'use strict';

const { execFileSync } = require('node:child_process');

// Windows exposes tsc as a .cmd shim. Run the local compiler directly
// with the same Node executable as the test runner, without a shell.
const compiler = require.resolve('typescript/bin/tsc');

function runCompiler(args, options) {
  return execFileSync(process.execPath, [compiler, ...args], options);
}

module.exports = { runCompiler };
