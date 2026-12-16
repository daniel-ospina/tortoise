import { build } from 'vite'
import react from '@vitejs/plugin-react'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { mkdirSync, rmSync, writeFileSync } from 'node:fs'

const scriptsDir = dirname(fileURLToPath(import.meta.url))
const dashboardDir = resolve(scriptsDir, '..')
const repoRoot = resolve(dashboardDir, '..', '..', '..')
const appsSrcDir = join(dashboardDir, 'src', 'sense-making-ui', 'mcp-apps')
const outDir = join(repoRoot, 'tortoise', 'ui_bundles')
const tmpRoot = join(dashboardDir, 'node_modules', '.cache', 'mcp-apps')

const BUNDLES = [
  { name: 'decision-card', html: 'decision-card.html', title: 'Tortoise Decision Card' },
  { name: 'goal-cascade-card', html: 'goal-cascade-card.html', title: 'Tortoise Goal Cascade Card' },
]

function inlineSingleFilePlugin(spec, destFile) {
  return {
    name: 'tortoise-inline-mcp-app',
    enforce: 'post',
    generateBundle(_options, bundle) {
      const cssParts = []
      const jsParts = []
      for (const [fileName, asset] of Object.entries(bundle)) {
        if (asset.type === 'asset' && fileName.endsWith('.css')) {
          cssParts.push(String(asset.source))
        } else if (asset.type === 'chunk' && fileName.endsWith('.js')) {
          jsParts.push(asset.code)
        }
      }
      const safeCss = cssParts.join('\n').replace(/<\/style>/gi, '<\\/style>')
      const safeJs = jsParts.join('\n').replace(/<\/script>/gi, '<\\/script>')
      const finalHtml = [
        '<!doctype html>',
        '<html lang="en">',
        '<head>',
        '<meta charset="UTF-8" />',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0" />',
        `<title>${spec.title}</title>`,
        `<style>${safeCss}</style>`,
        '</head>',
        '<body style="margin:0;padding:8px;background:#060b14;">',
        '<div id="root"></div>',
        `<script type="module">${safeJs}</script>`,
        '</body>',
        '</html>',
        '',
      ].join('\n')
      writeFileSync(destFile, finalHtml, 'utf8')
    },
  }
}

mkdirSync(outDir, { recursive: true })

for (const spec of BUNDLES) {
  const scratch = join(tmpRoot, spec.name)
  rmSync(scratch, { recursive: true, force: true })
  const destFile = join(outDir, `${spec.name}.html`)

  await build({
    root: appsSrcDir,
    configFile: false,
    logLevel: 'silent',
    plugins: [react(), inlineSingleFilePlugin(spec, destFile)],
    build: {
      outDir: scratch,
      emptyOutDir: true,
      cssCodeSplit: false,
      minify: 'esbuild',
      rollupOptions: {
        input: join(appsSrcDir, spec.html),
        output: {
          inlineDynamicImports: true,
        },
      },
    },
  })

  rmSync(scratch, { recursive: true, force: true })
}
