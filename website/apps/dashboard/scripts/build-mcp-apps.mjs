import { build } from 'vite'
import react from '@vitejs/plugin-react'
import { createHash } from 'node:crypto'
import { dirname, join, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { mkdirSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'

const scriptsDir = dirname(fileURLToPath(import.meta.url))
const dashboardDir = resolve(scriptsDir, '..')
const repoRoot = resolve(dashboardDir, '..', '..', '..')
const appsSrcDir = join(dashboardDir, 'src', 'sense-making-ui', 'mcp-apps')
const outDir = join(repoRoot, 'tortoise', 'ui_bundles')
const tmpRoot = join(dashboardDir, 'node_modules', '.cache', 'mcp-apps')
const senseMakingSrcDir = join(dashboardDir, 'src', 'sense-making-ui')
const SOURCE_SUFFIXES = new Set(['.js', '.jsx', '.css', '.html'])

const BUNDLES = [
  { name: 'decision-card', html: 'decision-card.html', title: 'Tortoise Decision Card' },
  { name: 'goal-cascade-card', html: 'goal-cascade-card.html', title: 'Tortoise Goal Cascade Card' },
]

// Freshness tripwire: hash every file under src/sense-making-ui/ so the committed
// tortoise/ui_bundles/*.html carry a marker tests/test_15703_ui_bundles.py can
// compare against the live source. Keep this algorithm in lock-step with
// _sense_making_source_hash() in that test.
function listSourceFiles(dir) {
  const out = []
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (statSync(full).isDirectory()) {
      out.push(...listSourceFiles(full))
    } else if (SOURCE_SUFFIXES.has(name.slice(name.lastIndexOf('.')))) {
      out.push({ rel: relative(senseMakingSrcDir, full).split(sep).join('/'), full })
    }
  }
  return out
}

function senseMakingSourceHash() {
  const digest = createHash('sha256')
  const entries = listSourceFiles(senseMakingSrcDir).sort((a, b) =>
    a.rel < b.rel ? -1 : a.rel > b.rel ? 1 : 0,
  )
  for (const { rel, full } of entries) {
    digest.update(Buffer.from(rel, 'utf8'))
    digest.update(Buffer.from([0]))
    digest.update(readFileSync(full))
    digest.update(Buffer.from([0]))
  }
  return digest.digest('hex')
}

function inlineSingleFilePlugin(spec, destFile, sourceHash) {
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
        `<meta name="tortoise-source-hash" content="${sourceHash}" />`,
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
const sourceHash = senseMakingSourceHash()

for (const spec of BUNDLES) {
  const scratch = join(tmpRoot, spec.name)
  rmSync(scratch, { recursive: true, force: true })
  const destFile = join(outDir, `${spec.name}.html`)

  await build({
    root: appsSrcDir,
    configFile: false,
    logLevel: 'silent',
    plugins: [react(), inlineSingleFilePlugin(spec, destFile, sourceHash)],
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
