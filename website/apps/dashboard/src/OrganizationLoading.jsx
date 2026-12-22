import { useId } from 'react'
import './OrganizationLoading.css'

// A small set of landmarks for the shell plates and the surrounding constellation.
// The dots and mesh share coordinates so the joints meet exactly at rest.
const plates = [
  [[112,150],[127,113],[149,99],[151,126],[135,159]],
  [[151,126],[149,99],[183,76],[215,87],[222,126],[205,166],[135,159]],
  [[222,126],[215,87],[252,63],[299,77],[311,121],[291,166],[205,166]],
  [[311,121],[299,77],[328,67],[367,89],[380,119],[358,159],[291,166]],
  [[380,119],[367,89],[389,98],[412,144],[358,159]],
  [[127,113],[148,81],[181,54],[183,76],[149,99]],
  [[183,76],[181,54],[212,38],[248,35],[252,63],[215,87]],
  [[252,63],[248,35],[290,33],[328,46],[328,67],[299,77]],
  [[328,67],[328,46],[361,65],[389,98],[367,89]],
]

function plateContours(scale) {
  return plates.map((plate) => {
    const cx = plate.reduce((s, [x]) => s + x, 0) / plate.length
    const cy = plate.reduce((s, [, y]) => s + y, 0) / plate.length
    const vertices = plate.map(([x, y]) => [
      Math.round(cx + (x - cx) * scale),
      Math.round(cy + (y - cy) * scale),
    ])
    let d = 'M' + vertices[0]
    vertices.forEach(([x, y], i) => {
      const [u, v] = vertices[(i + 1) % vertices.length]
      d += `Q${(u + x) / 2} ${(v + y) / 2 - 4 * scale} ${u} ${v}`
    })
    return d + 'Z'
  }).join('')
}

const outline = plateContours(1)
const contours = [0.89, 0.76, 0.59, 0.41].map(plateContours).join('')
const points = [
  [42,147],[70,119],[83,230],[97,90],[144,49],[218,14],[353,30],[409,67],[442,50],
  [518,65],[547,117],[495,162],[464,194],[418,232],[290,236],[241,252],[53,192],
  [192,184],[196,208],[186,230],[169,248],[181,260],[205,255],[220,236],[231,214],
  [352,215],[353,240],[370,251],[395,249],[383,232],[383,207],[123,169],[96,191],
  [68,200],[118,197],[370,161],[406,152],[431,125],[448,92],[463,81],[481,78],
  [498,86],[511,98],[511,115],[501,130],[483,135],[467,143],[456,158],[445,173],
  [431,186],[415,194],[396,197],[379,192],[409,164],[425,149],[437,131],[457,93],
  [420,178],[436,164],[448,145],[459,127],[480,124],[501,121],[124,183],[111,215],
  [91,242],[87,257],[120,264],[152,258],[146,242],[152,227],[164,214],[176,202],
  [319,185],[314,202],[317,218],[326,233],[345,261],[377,268],[411,262],[391,237],
  [385,221],[150,192],[144,211],[132,228],[120,243],[127,207],[107,241],[345,221],
  [364,203],[369,223],[378,240],[335,224],[96,177],[104,161],[117,127],[134,95],
  [156,67],[185,45],[219,32],[255,28],[291,30],[325,40],[356,59],[381,85],[400,116],
  [407,132],[407,183],[355,197],[301,204],[265,205],[229,205],[157,200],[139,197],
  [144,183],[168,186],[216,189],[264,189],[288,187],[336,183],[360,179],[383,174],
  [154,175],[202,180],[250,181],[298,179],[346,174],[370,169],[415,154],[128,159],
  [176,166],[224,169],[272,169],[320,166],[149,99],[151,126],[183,76],[215,87],
  [222,126],[252,63],[299,77],[311,121],[328,67],[367,89],[380,119],[358,159],
  [412,144],[181,54],[212,38],[248,35],[291,54],
]

// Generate one mesh path once. Only the sparks move independently.
const mesh = points.map(([x, y]) => {
  const distance = ([u, v]) => (x - u) ** 2 + (y - v) ** 2
  return points.filter(p => p[0] > x && distance(p) < 59 ** 2)
    .sort((a, b) => distance(a) - distance(b))
    .slice(0, 2)
    .map(p => `M${x} ${y}L${p}`).join('')
}).join('')

export function OrganizationLoading() {
  const id = useId()
  return (
    <div className="org-loading" role="status">
      <svg viewBox="0 0 590 296" aria-hidden="true" focusable="false">
        <defs>
          <linearGradient id={id + 'line'} x2=".2" y2="1">
            <stop stopColor="#d6f7ff" />
            <stop offset=".5" stopColor="#77e6f5" />
            <stop offset="1" stopColor="#5799b4" />
          </linearGradient>
          <radialGradient id={id + 'shell'} cx=".55" cy=".32" r=".66">
            <stop stopColor="#226378" stopOpacity=".6" />
            <stop offset="1" stopColor="#0b2636" stopOpacity=".22" />
          </radialGradient>
          <radialGradient id={id + 'aura'}>
            <stop stopColor="#abffff" />
            <stop offset=".22" stopColor="#62f8ff" stopOpacity=".6" />
            <stop offset="1" stopColor="#00c2df" stopOpacity="0" />
          </radialGradient>
        </defs>
        <path className="org-mesh" d={mesh} fill="none" stroke="#6ee4fa" strokeOpacity=".26" strokeWidth=".7" />
        <g className="org-ink" fill="none" stroke={`url(#${id}line)`} strokeLinejoin="round" strokeLinecap="round">
          <path fill="#08212e" opacity=".58" d="M192 184 Q206 210 180 236 L166 252 Q161 262 197 259 L207 254 Q217 244 226 222 L235 206 M348 200 Q356 225 352 244 Q357 255 394 250 Q401 244 391 239 L383 232 Q378 204 394 185" />
          <path d="M123 169 Q92 201 66 199 Q85 213 134 191" />
          <path className="org-trace" pathLength="1" strokeWidth="1.65" fill="#1c647455" d="M370 161 Q410 163 432 123 C441 107 445 86 465 80 C484 73 499 84 507 96 Q517 99 514 111 L508 120 Q506 133 485 135 Q467 136 455 159 Q433 199 388 197 L362 184" />
          <path d="M409 164 Q432 146 443 119 Q459 71 492 89 M415 180 Q437 170 449 142 Q458 119 479 124 Q500 128 513 111 M469 115 Q487 120 505 115 L512 111 M497 98 l5 1 M456 97 Q472 83 487 98 Q489 111 472 114 Q457 110 456 97 M461 98 Q474 87 482 99 Q474 112 461 98" />
          <path fill="#1c647455" strokeWidth="1.55" d="M129 167 Q120 197 113 213 L91 242 Q80 250 89 259 Q99 266 138 263 L152 259 Q153 250 146 243 Q148 225 172 208 L189 181 M323 177 Q304 208 325 231 L345 262 Q352 271 397 267 L411 262 Q412 254 397 248 Q380 220 382 192 L365 178" />
          <path opacity=".6" d="M150 192 Q150 208 127 234 L115 250 M130 195 Q127 217 105 243 M344 204 Q340 223 362 251 M364 197 Q363 221 383 248 M329 215 Q345 236 350 253 M121 215 Q130 221 152 225 M326 226 Q354 219 381 225" />
          <path d="M90 261 q5 -21 14 0 5 -21 14 0 5 -21 14 0 5 -21 14 0 M351 265 q-1 -23 14 -2 -1 -23 14 0 -1 -23 14 0 -1 -23 14 0" />
          <path className="org-trace" pathLength="1" strokeWidth="1.85" fill={`url(#${id}shell)`} d="M96 177 Q107 155 116 130 C143 62 193 29 252 28 C322 24 378 60 404 126 Q410 140 428 160 Q436 168 422 176 C359 211 197 214 108 190 Q88 185 96 177Z" />
          <path strokeWidth="1.3" d="M111 186 Q225 231 397 188 M99 174 C168 194 340 198 427 160 M105 165 C177 187 344 190 420 152 M110 155 C190 175 358 176 413 144" />
          <path d={outline} opacity=".83" />
          <path d={contours} strokeWidth=".65" opacity=".36" />
          <path strokeDasharray="3 5" opacity=".6" d="M66 176 Q83 175 105 121 M130 83 Q191 -2 310 24 M309 13 Q392 41 414 121 M443 67 Q496 47 530 100 M205 225 Q258 237 311 222" />
          <circle cx="472" cy="99" r="17" fill={`url(#${id}aura)`} stroke="none" />
          <circle cx="472" cy="99" r="4" fill="#d5ffff" />
        </g>
        {points.map(([x, y], i) => {
          const bright = i % 4 === 0
          return (
            <g key={i} className="org-spark" style={{
              '--dx': `${(i * 137) % 512 + 39 - x}px`,
              '--dy': `${(i * 97) % 228 + 30 - y}px`,
              '--delay': `${x * .8 + (i * 59) % 180}ms`,
            }}>
              {bright && <circle className="org-halo" cx={x} cy={y} r="13" fill={`url(#${id}aura)`} />}
              <circle cx={x} cy={y} r={bright ? 2.55 : 1.5} fill={bright ? '#d7ffff' : '#6cdeef'} opacity={bright ? 1 : .68} />
            </g>
          )
        })}
      </svg>
      <h1>Creating your organization…</h1>
      <p className="dim">We’re setting up your shared memory.</p>
    </div>
  )
}
