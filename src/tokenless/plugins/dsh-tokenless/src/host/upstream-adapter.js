/**
 * Re-export the upstream DSH adapter during in-repo development.
 * scripts/build.mjs replaces this module inside the packaged dist/ directory
 * with a bundled copy from the selected ANOLISA source tree.
 */
export * from '../../../../adapters/tokenless/dsh/dist/index.js'
