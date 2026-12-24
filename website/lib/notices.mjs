import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

// Review the original text before accepting any change. Some packages have multiple notices.
// Vendored modules have no independent version. Pin their manifests and use the Next version.
const vendored = new Map([
  ['next/dist/compiled/buffer', ['buffer', 'beec4c77cd84bb8bbcbd9ad3ddc435bf9b4369884a56cb2c4cfb9e8805eb87cb']],
  ['next/dist/compiled/process', ['process', 'f1c6ff9dc88ded25db7f9e314b18124c8e5648c8fa4de324968d6c83914a5cfd']],
  ['next/dist/compiled/react', ['react-builtin', 'fb4380ed22c1097c949a85521bd0a79f93605f7f8f8e21536d842694c5116eb8']],
  ['next/dist/compiled/react-dom', ['react-dom-builtin', '712ab1adfd466f020cd280d675fdbd346f1530d02172171e5817e81337ea2d2d']],
  ['next/dist/compiled/react-server-dom-turbopack', ['react-server-dom-turbopack-builtin', 'baa7cf749d2c9f7c4d2fa3ec12611a7eb5ab63d5ffeb95485f89e403c2a68091']],
  ['next/dist/compiled/scheduler', ['scheduler-builtin', 'dd051684f59e6c0bdcc2a3b32f11ffebe6f11979cc6e677f2bc85c9d60471072']],
]);

// Install path, version, file, SHA-256 and optional inclusive comment line ranges.
const inputs = [
  ['@base-ui/react', '1.10.0', 'LICENSE', '07fc1b39d69d14bc7d40482a628f47226258eb01265db68ae684944b916beb2a'],
  ['@base-ui/utils', '0.6.0', 'LICENSE', '07fc1b39d69d14bc7d40482a628f47226258eb01265db68ae684944b916beb2a'],
  ['@fontsource-variable/inter', '5.3.2', 'LICENSE', '3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345'],
  ['@fumadocs/base-ui', '16.20.1', 'LICENSE', '6d36549f2f0312586bb6d75c41b8007ea7557482aecfce6378f7713ced76766e'],
  ['fumadocs-core', '16.20.1', 'LICENSE', '6d36549f2f0312586bb6d75c41b8007ea7557482aecfce6378f7713ced76766e'],
  ['khroma', '2.1.0', 'license', '66b333b0f66759a0b710459e03f7029abe17f4358114a128d2c972e642961b49'],
  ['lucide-react', '1.87.0', 'LICENSE', 'b495047bd93a9b06913511076f504daba17d5bbeb3e0650f3bb53a4220329c57'],
  ['mermaid', '12.4.1', 'LICENSE', 'ec9fb67dcb25eccc416ed56e1aab819222c805a2a4bfe4cb19e7556bf2ffde80'],
  ['mermaid', '12.4.1', 'THIRD_PARTY_NOTICES', 'f02144da250c3edd48ec98363e65b5504d9d3470f6d18e830b20800b33f9b6d6'],
  ['next', '16.5.3', 'license.md', 'ee765244e2d59f5234d474f62e0766fa0c8b99af967fdd4c0cb8dcb0c76ea224'],
  ['next-themes', '0.4.6', 'license.md', 'b5acfd21b3b61508365224c40ec1b03ec71091248baaf989d4be916551e7d532'],
  ['react', '19.3.1', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['react-dom', '19.3.1', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['tailwindcss', '4.3.5', 'LICENSE', '60e0b68c0f35c078eef3a5d29419d0b03ff84ec1df9c3f9d6e39a519a5ae7985'],
  ['dompurify', '3.5.2', 'LICENSE', 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30'],
  ['dompurify', '3.5.2', 'dist/purify.es.mjs', 'aa3b20de26dbda544430da8270bb0dae20ca999d5d0fd8217631f0aeaef476c4', [[1, 1], [35, 35]]],
  ['dompurify', '3.5.2', 'LICENSE-MPL', 'fab3dd6bdab226f1c08630b1dd917e11fcb4ec5e1e020e2c16f83a0a13863e85'],
  ['katex', '0.18.10', 'LICENSE', '766ccc1f306c885aa45542a9846bbd0a505b27a0374f146778171c2254ce18e3'],
  ['katex', '0.18.10', 'dist/katex.js', '5b4e586130d33c0aef7c046c03617bc8018cdb81dbf88c248c79036f27601e2a', [[116, 116], [6963, 6967]]],
  ['cytoscape', '3.35.1', 'LICENSE', 'eb319c6e6f233607f71e8e2f450391751883cfc0eeb3ca7ef574c13d1d9c2203'],
  ['cytoscape', '3.35.1', 'dist/cytoscape.esm.mjs', '8ad98d4545811dc4f4ebe4cf79d35dc153cf49ac27a1cf99c01f89e47f5dc140', [[417, 417], [3393, 3393], [5071, 5072], [5744, 5745], [6027, 6028], [6629, 6633], [12429, 12435], [15295, 15296], [15383, 15383], [21296, 21304], [23878, 23880], [26092, 26092]]],
  ['marked', '16.4.2', 'LICENSE.md', '8e3a3f82f59a60958f56ca08f445647c32a4733dc7ca6c2c46f6eb898471ab9c'],
  ['marked', '16.4.2', 'lib/marked.esm.js', '6540aa2544be84b3abdd9424fa287120e9ed7c7600512dd92c097493121a5951', [[1, 6]]],
  ['dayjs', '1.11.23', 'LICENSE', '5faab7526d055651be3aab769d58897be6bd91f3d39d137f25f12dba1b31d5dc'],
  ['roughjs', '4.6.6', 'LICENSE', 'dca9a392272606ac748ac0976a2a1133f14eef841c27beaa51a844d53c56a09d'],
  ['@upsetjs/venn.js', '2.0.0', 'LICENSE', '6a3508febf2cfccfee96597394543a6154a4bb0b1f91f28404be42c09e9fcb54'],
  ['cytoscape-fcose', '2.2.0', 'LICENSE', '2837634f403949215760fcdd2fa1ed0c64875d02099ecc8318c704b852f1421d'],
  ['layout-base', '1.0.2', 'LICENSE', 'eabb762d8a95109a39c9be3247325529a5239a7aca327d909c3ccdc41f3a06bf'],
  ['layout-base', '1.0.2', 'layout-base.js', 'c7fdd9f59676fadd6c4a9c0fd6aa51d1ce8497695d396a7bdd98ffc95788b8ea', [[1614, 1619], [3151, 3151], [3983, 3988]]],
  ['cytoscape-fcose/node_modules/layout-base', '2.0.1', 'LICENSE', 'eabb762d8a95109a39c9be3247325529a5239a7aca327d909c3ccdc41f3a06bf'],
  ['cytoscape-fcose/node_modules/layout-base', '2.0.1', 'layout-base.js', 'ec15ab5df9af3f20708f4faab994accf91cda71848cd5bb10a23432cc50b6745', [[1632, 1637], [3220, 3220], [4232, 4237], [4319, 4528]]],
  // Additional browser modules identified by the static export graph.
  ['@braintree/sanitize-url', '7.1.2', 'LICENSE', '0984740e0c3d725c8044dec7edcefe1dbce180ef5a7bc710c251e19607000158'],
  ['@chevrotain/gast', '13.2.0', 'LICENSE.txt', 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30'],
  ['@chevrotain/regexp-to-ast', '13.2.0', 'LICENSE.txt', 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30'],
  ['@chevrotain/utils', '13.2.0', 'LICENSE.txt', 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30'],
  ['@floating-ui/core', '1.8.1', 'LICENSE', '0e4c9a9b6c71019cbbea3bdc20b01223110a9035700f9c960c8fcbf78c2325ce'],
  ['@floating-ui/dom', '1.8.1', 'LICENSE', '0e4c9a9b6c71019cbbea3bdc20b01223110a9035700f9c960c8fcbf78c2325ce'],
  ['@floating-ui/react-dom', '2.1.10', 'LICENSE', '0e4c9a9b6c71019cbbea3bdc20b01223110a9035700f9c960c8fcbf78c2325ce'],
  ['@floating-ui/utils', '0.2.13', 'LICENSE', '0e4c9a9b6c71019cbbea3bdc20b01223110a9035700f9c960c8fcbf78c2325ce'],
  ['@fuma-translate/react', '1.0.2', 'LICENSE', '0360e39059f75e3657c7c0beb76f9ccd1e8c9809d8f538ee1b426812cf1ce1fb'],
  ['@iconify/utils', '3.1.8', 'license.txt', 'a86793ac023162ce98b91899601c15f6712f44943163c4f92a0a4bf89152b3bf'],
  ['@mermaid-js/parser', '2.0.1', 'LICENSE', 'd374061c40bfb6f99c5033290caefda97a9b3e7e477e5ee02f487143ef2177e8'],
  ['@swc/helpers', '0.5.24', 'LICENSE', 'd96eba1f1881334d50ffc144276dfa98e147a415e7c591ecdfcb81680361dc91'],
  ['chevrotain', '13.2.0', 'LICENSE.txt', 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30'],
  ['class-variance-authority', '0.7.1', 'LICENSE', '0ccbf956cffc8dcf515809433cb5242ee67c94513d46e48c261d68d0880de406'],
  ['clsx', '2.1.1', 'license', '9a9edad7baae52622bddf3c15b2ef8a33d2c89f2d25408ad13e8a7481c6b0c97'],
  ['cn', '0.5.2', 'LICENSE', '00ff8408e93e2ecc4d90c0edeabdf434100c3aff50acc5d330e17eccd4a3faa5'],
  ['comma-separated-tokens', '2.0.3', 'license', 'ca4662cb5d1b738fbe5350c0d5485ba11773b4b7208974082ae6e129a52d631d'],
  ['compute-scroll-into-view', '3.2.2', 'LICENSE', 'dfe2b2d612c7c1de1f32dcab5969bd68ecac0022a7582ca8cd4594729b9c8664'],
  ['cose-base', '1.0.3', 'LICENSE', '5fb3cf4a14c3c5af6e473a192df8bca10c77754e3a0c6492c79fb92a76a5478a'],
  ['cytoscape-cose-bilkent', '4.1.0', 'LICENSE', '440fc58a56a12814e417d2b341da89b050da052dc75bdb235607d37ec5fe74ef'],
  ['cytoscape-fcose/node_modules/cose-base', '2.2.0', 'LICENSE', '5fb3cf4a14c3c5af6e473a192df8bca10c77754e3a0c6492c79fb92a76a5478a'],
  ['d3-array', '3.2.5', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-axis', '3.0.1', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-color', '3.1.1', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-format', '3.1.3', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-hierarchy', '3.1.3', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-interpolate', '3.0.2', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-path', '3.1.1', 'LICENSE', 'f5dff44740d51a1849b4d16b657eccf60577fb5d28d8ee46d33dcc780a11f94a'],
  ['d3-sankey', '0.12.3', 'LICENSE', '2bf785e778d67a4f5266cffcd4f2cc5bb98cde73791666e7efeb8002ba32dfa5'],
  ['d3-sankey/node_modules/d3-array', '2.12.1', 'LICENSE', '0747bebeb06b10954913149be9b9a8bdf6fad3e6fdcbd9f9524e7a94c13d2cea'],
  ['d3-sankey/node_modules/d3-path', '1.0.9', 'LICENSE', 'b8265327ab678f554800e71188b1cc6b1ff57522e292d2b1c0be66f27cf328b6'],
  ['d3-sankey/node_modules/d3-shape', '1.3.7', 'LICENSE', '7eea8533ea92bd8c32a901e89ecb0305890905bb12711449565ddff96891146d'],
  ['d3-scale', '4.0.3', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-scale-chromatic', '3.1.1', 'LICENSE', '667e7fd523c85aefbe152167ae59d6cdc0f944720c11d1f17ecef8783d1dcb9b'],
  ['d3-selection', '3.0.1', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-shape', '3.2.1', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-time', '3.1.1', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['d3-time-format', '4.1.1', 'LICENSE', '2a6d2d5f32ba0b755ddbc1c833f766e30cdbe6ebe9a6d4e3e24427721f0b63d3'],
  ['dagre-d3-es', '7.0.14', 'LICENSE.md', 'd01eb84ccce437dbf5fd40853bceea0f287930920acea066597a4a25ead63858'],
  ['decode-named-character-reference', '1.3.0', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['elkjs', '0.12.2', 'LICENSE.md', '637e81f4a1b6b4079535c499fca05e238cf7605c1ff5b76d60d7da7ce96700c9'],
  ['es-toolkit', '1.54.0', 'LICENSE', '51f3674294d988d89dbebd31273baaeb3c697a15482d9699b14d1fded2e132a7'],
  ['es-toolkit', '1.54.0', 'NOTICE', '11ee5e3bce9b0a4dde7f73811caf98978e710228d891c3111ad8ef8d7d2a916f'],
  ['hast-util-from-dom', '5.0.1', 'license', 'c01b44788e1829e81cb20d621c93c07a08ea010063118b956739f2ab050d17ca'],
  ['hast-util-parse-selector', '4.0.0', 'license', 'ca4662cb5d1b738fbe5350c0d5485ba11773b4b7208974082ae6e129a52d631d'],
  ['hastscript', '9.0.3', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['lodash-es', '4.18.1', 'LICENSE', 'f71e8ed126b46346494aad5486874cd8f0aafe95092ed67d2e3cb6110f939abc'],
  ['micromark', '4.0.3', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-core-commonmark', '2.0.4', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-extension-gfm-table', '2.1.2', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-factory-destination', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-factory-label', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-factory-space', '2.1.0', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-factory-title', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-factory-whitespace', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-character', '2.1.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-chunked', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-classify-character', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-combine-extensions', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-decode-numeric-character-reference', '2.0.2', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-edit-map', '1.0.0', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-encode', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-html-tag-name', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-normalize-identifier', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-resolve-all', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-sanitize-uri', '2.0.1', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['micromark-util-subtokenize', '2.1.0', 'license', 'dd1081884a92952802f4803110a6bb543acea9a814c786d58605b4c1219b5ebb'],
  ['next/dist/compiled/buffer', '16.5.3', 'LICENSE', '06bafa45fdad2579ba0e43b0c9b2c6290287c99c4203c300254a462b38a307f6'],
  ['next/dist/compiled/process', '16.5.3', 'LICENSE', '59a400d04c5078579acc27ddd6452c1bdf763f9506e01364700935fbb1a7c91b'],
  ['next/dist/compiled/react', '16.5.3', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['next/dist/compiled/react-dom', '16.5.3', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['next/dist/compiled/react-server-dom-turbopack', '16.5.3', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['next/dist/compiled/scheduler', '16.5.3', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['property-information', '7.2.0', 'license', '5d0698266086f217bb11ea0499d33453e401fe479fb9126ad04e625e63d3557b'],
  ['scroll-into-view-if-needed', '3.2.1', 'LICENSE', '62b9f69bb4ccf131e7e4cc8ce6ec5b4acf3d9848f0ac73c3c2f285d716ff1b5c'],
  ['space-separated-tokens', '2.0.2', 'license', 'ca4662cb5d1b738fbe5350c0d5485ba11773b4b7208974082ae6e129a52d631d'],
  ['stylis', '4.4.0', 'LICENSE', '88c579c6ee44b41137a21321190d177982e5b17d4fa1b83a4a2e3ea325a8fc9a'],
  ['ts-dedent', '2.3.0', 'LICENSE', 'eff13095d9d762c3bd9dda74370c81e2130c28f2691bc455603abf973bac25b9'],
  ['use-sync-external-store', '1.7.0', 'LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  ['web-namespaces', '2.0.1', 'license', 'ca4662cb5d1b738fbe5350c0d5485ba11773b4b7208974082ae6e129a52d631d'],
  ['zbsearch', '4.0.6', 'LICENSE.md', '2bb6874a2a66438ea1421ab19fa67c569608cafefa1e4ae2161ba82fd1764a4d'],
  // Embedded credits in the analyzed files.
  ['class-variance-authority', '0.7.1', 'dist/index.mjs', '3e9deb809896235089fd6719c56631f25bd67878100d5fa771a4864bfbd0e299', [[1, 15]]],
  ['d3-array', '3.2.5', 'dist/d3-array.mjs', 'b219965735dbd3c8a63fdd32ad2823a8f34f421399568f1ff6ae8391ce28df41', [[1, 1], [873, 874]]],
  ['d3-axis', '3.0.1', 'dist/d3-axis.mjs', '4ff250e2186d4742978eee2e6b93ea625c8547288deae43ca931a43a92a00b56', [[1, 1]]],
  ['d3-color', '3.1.1', 'dist/d3-color.mjs', 'f238c4a8913ec1e401d5ccfc19899cd52ca9553de72575aaf7ab630a7b4d4aca', [[1, 1]]],
  ['d3-format', '3.1.3', 'dist/d3-format.mjs', '5f28325597f15aa09906d4e99dfde49ec6ee771200a31ddbb66e68c56c7b7110', [[1, 1]]],
  ['d3-hierarchy', '3.1.3', 'dist/d3-hierarchy.mjs', 'cc421fc190901aa4b5e181610ea4ec7fc5b48be043cf2b5faebd3bf63bc42b5c', [[1, 1]]],
  ['d3-interpolate', '3.0.2', 'dist/d3-interpolate.mjs', 'f47f6d11226dad08521c51be3cdfaa8a27b4327203ee64a0d3605843a10ef579', [[1, 1]]],
  ['d3-path', '3.1.1', 'dist/d3-path.mjs', '3ec8f253f34e9a54755da17b83a836b5300f96e20baa7e9d39779b43c7f8d005', [[1, 1]]],
  ['d3-scale-chromatic', '3.1.1', 'dist/d3-scale-chromatic.mjs', 'fd916d4ea4684f98d87d6c3db3ff277bbd7288834f39bf63db8fb1283a41d118', [[1, 1]]],
  ['d3-scale', '4.0.3', 'dist/d3-scale.mjs', '1f2f8b07da49299cd8783a7073239e939c5eb96c6e88abf062425c9173c585b8', [[1, 1]]],
  ['d3-selection', '3.0.1', 'dist/d3-selection.mjs', '45f0cfa0c4ffc5653f7cc3ef4aa158ac9cc9235865b451b1dedb7a7dff0158bf', [[1, 1]]],
  ['d3-shape', '3.2.1', 'dist/d3-shape.mjs', '07286654e9aad70c7645ae6f901900d15c5730d3fc74a80b4aae91d28b3ff0fa', [[1, 1]]],
  ['d3-time-format', '4.1.1', 'dist/d3-time-format.mjs', '0504faf7bf4937188703b729513e251c3b19bf2780bfaaa236b332d84a7b97e1', [[1, 1]]],
  ['d3-time', '3.1.1', 'dist/d3-time.mjs', '44b040313fe66c8706208e3ccd8cea09b7d40f22646f7c0ac760c9c55f5cc712', [[1, 1]]],
  ['elkjs', '0.12.2', 'lib/elk.bundled.js', 'f17e0d78eb2b7262907c4503376399f75a4c6e78cfbc6ad677c94a3def5cd54c', [[14, 27], [6713, 6726]]],
  ['@fumadocs/base-ui', '16.20.1', 'dist/vendor/lucide-react/dist/esm/Icon.js', '9ae6eeef22215042e4e4005649a82d5e0dcc690e19433ac410244677626d3261', [[8, 13]]],
  ['katex', '0.18.10', 'dist/katex.mjs', '694a531495903e374957e9a9c904a402e2f413762635df486c4cf6163320d1aa', [[67, 67]]],
  ['lucide-react', '1.87.0', 'dist/esm/Icon.mjs', 'ddea013b358b84b9ec8733642921accd931f632e8efc22352ec51ebb403db01a', [[3, 8]]],
  ['next', '16.5.3', 'dist/client/lib/javascript-url.js', 'd69077d0f22e17834ce7972e4efa87b79798dc9425a3dae9ef11bc94e6ef0c94', [[1, 1]]],
  ['next/dist/compiled/buffer', '16.5.3', 'index.js', '16f540cea3ec2c29e3086391184da173d37a328c5351e2b46c1fd7b22f65df0d', [[2, 7], [8, 8]]],
  ['next/dist/compiled/react-dom', '16.5.3', 'cjs/react-dom-client.production.js', 'c5e1da94fbffa550bca9ed32577419a2f42ff0afe3f94b70dd7b2a7a1d27c3ec', [[1, 9]]],
  ['next/dist/compiled/react-dom', '16.5.3', 'cjs/react-dom.production.js', '9f4d6014ce96a4417c834d114763a27ae0b9c07b071e8f5d1f5f7da6ecf0c4fe', [[1, 9]]],
  ['next/dist/compiled/react-server-dom-turbopack', '16.5.3', 'cjs/react-server-dom-turbopack-client.browser.production.js', 'c77d03ea40d2958847e08a145f122200abf9bc06d00a6e107dd72dec20faa54f', [[1, 9]]],
  ['next/dist/compiled/react', '16.5.3', 'cjs/react-jsx-runtime.production.js', '1e46f15002696985e80c61d47aaa30dabb03c954270a690f5f7dfbbacfa9002b', [[1, 9]]],
  ['next/dist/compiled/react', '16.5.3', 'cjs/react.production.js', '3b46aae80f49c4920860caacb1852a7fad0182e2c63ae84b0c70a6863b8252a6', [[1, 9]]],
  ['next/dist/compiled/scheduler', '16.5.3', 'cjs/scheduler.production.js', '679adff761d31e9426604f80c0e99be44a3e6f4c6834b0218ecf0312a67c171f', [[1, 9]]],
  ['next', '16.5.3', 'dist/shared/lib/router/utils/format-url.js', '57e96f1073e61c43fb036d192c281e5077372d3756232ad8ca2fe9618f37626e', [[1, 21]]],
  ['use-sync-external-store', '1.7.0', 'cjs/use-sync-external-store-shim.production.js', 'e8c2f1808804d75c9e0ffab8c37329b34f356140275dea0efe1e75684ded14fa', [[1, 9]]],
  ['use-sync-external-store', '1.7.0', 'cjs/use-sync-external-store-shim/with-selector.production.js', 'fc76f309604db72c728d7c46cc593c6bba65e3f3d00dd38a1c32032927bb94d8', [[1, 9]]],
  ['zbsearch', '4.0.6', 'dist/browser/utils.js', '615c1eadacd60918a0062cf302cb44099c13fb2a48c700cf4dc8e16f926c9bca', [[193, 194], [589, 589]]],
];

// Next 16.5.3 release inputs. Only versions identified in the code are marked observed.
// https://github.com/vercel/next.js/blob/975316f40fa35190800c810527eeeeba42f09310/pnpm-lock.yaml
const bundled = [
  // https://raw.githubusercontent.com/zloirock/core-js/d1e7889678f9d09ee4bb1d6bbd3184462567c730/LICENSE
  ['core-js@3.38.1 (Next 16.5.3 browser version)', 'notices/core-js.LICENSE.txt', '51aff0fa92ac49e01ce6ba0fed992b0a34f8afe15203dd5f38c43f9e88b0167b'],
  // https://raw.githubusercontent.com/JakeChampion/fetch/cc84bc284bd2d8eeddaf1c6a68e02e5329482f97/LICENSE
  ['whatwg-fetch@3.0.0 (Next 16.5.3 release lock)', 'notices/whatwg-fetch.LICENSE.txt', '05a4adff1d99954f18ed2ef89d47b4567cdba599635ddbe9393a95b9d48b2643'],
  // https://raw.githubusercontent.com/sindresorhus/object-assign/a89774b252c91612203876984bbd6addbe3b5a0e/license
  ['object-assign@4.1.1 (Next 16.5.3 release lock)', 'notices/object-assign.LICENSE.txt', '6fb9754611c20f6649f68805e8c990e83261f29316e29de9e6cedae607b8634c'],
  // https://raw.githubusercontent.com/beatgammit/base64-js/88957c9943c7e2a0f03cdf73e71d579e433627d3/LICENSE
  ['base64-js@1.5.1 (Next 16.5.3 release lock)', 'notices/base64-js.LICENSE.txt', '5b37224c080cdcc97c871ada971c224e9926370fe74f11b539aa1cf9f3b1aca1'],
  // https://raw.githubusercontent.com/feross/ieee754/b60d148be9cad718f9ff007c211c2427cdc180a4/LICENSE
  ['ieee754@1.2.1 (Next 16.5.3 release lock)', 'notices/ieee754.LICENSE.txt', '18d45466ba3253deae04667e267a91ea8de8548f18c1125264d1c9db28194cc1'],
  // https://raw.githubusercontent.com/feross/buffer/d7b15a178294ebc85368aac87b0831dc48d6fba8/LICENSE
  ['buffer@5.6.0 (Next 16.5.3 release lock)', 'node_modules/next/dist/compiled/buffer/LICENSE', '06bafa45fdad2579ba0e43b0c9b2c6290287c99c4203c300254a462b38a307f6'],
  // https://raw.githubusercontent.com/defunctzombie/node-process/557aa46f283caccce603dbb9c376b3d81067c510/LICENSE
  ['process@0.11.10 (Next 16.5.3 release lock)', 'node_modules/next/dist/compiled/process/LICENSE', '59a400d04c5078579acc27ddd6452c1bdf763f9506e01364700935fbb1a7c91b'],
  // https://raw.githubusercontent.com/facebook/react/89d7b2b4afda0e557dca094fa571779259e853db/LICENSE
  ['react@19.3.0-canary-89d7b2b4-20261123 (Next 16.5.3 browser version)', 'node_modules/next/dist/compiled/react/LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  // https://raw.githubusercontent.com/facebook/react/89d7b2b4afda0e557dca094fa571779259e853db/LICENSE
  ['react-dom@19.3.0-canary-89d7b2b4-20261123 (Next 16.5.3 browser version)', 'node_modules/next/dist/compiled/react-dom/LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  // https://raw.githubusercontent.com/facebook/react/89d7b2b4afda0e557dca094fa571779259e853db/LICENSE
  ['scheduler@0.28.0-canary-89d7b2b4-20261123 (Next 16.5.3 release lock)', 'node_modules/next/dist/compiled/scheduler/LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
  // https://raw.githubusercontent.com/facebook/react/89d7b2b4afda0e557dca094fa571779259e853db/LICENSE
  ['react-server-dom-turbopack@19.3.0-canary-89d7b2b4-20261123 (Next 16.5.3 release lock)', 'node_modules/next/dist/compiled/react-server-dom-turbopack/LICENSE', 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'],
];

export function extractCredit(lines, first, last, label) {
  const invalid = () => new Error(`Invalid credit for ${label}`);
  if (!Number.isInteger(first) || !Number.isInteger(last) ||
      first < 1 || last < first || last > lines.length) throw invalid();

  const credit = lines.slice(first - 1, last).join('');
  let end = 0;
  while (end < credit.length) {
    const rest = credit.slice(end).trimStart();
    if (!rest) break;
    const start = credit.length - rest.length;
    if (rest.startsWith('/*')) {
      const close = credit.indexOf('*/', start + 2);
      if (close < 0) throw invalid();
      end = close + 2;
    } else if (rest.startsWith('//')) {
      const newline = credit.indexOf('\n', start);
      end = newline < 0 ? credit.length : newline + 1;
    } else {
      if (!end || rest.startsWith('/') || rest.startsWith('*/') || credit[end - 1] === '\n') throw invalid();
      return credit.slice(0, end);
    }
  }
  if (!end) throw invalid();
  return credit;
}

export function notices(read = readFileSync) {
  const groups = new Map();
  let lock;
  try {
    lock = JSON.parse(read('package-lock.json').toString()).packages;
  } catch {
    throw new Error('Cannot read package-lock.json for website notices.');
  }
  const integrity = new Map();
  for (const [path, version, file, digest, ranges] of inputs) {
    const alias = path === '@fumadocs/base-ui';
    const vendor = vendored.get(path);
    const name = vendor ? vendor[0] : path.split('/node_modules/').at(-1);
    const dir = 'node_modules/' + (alias ? 'fumadocs-ui' : path);
    const root = vendor ? 'node_modules/next' : dir;
    const pinned = lock?.[root];
    let pkg, metadata, text;
    try {
      metadata = read(dir + '/package.json');
      pkg = JSON.parse(metadata.toString());
      // The Fumadocs alias omits the license documented in README.md.
      text = read(alias && file === 'LICENSE' ? 'notices/fumadocs-base-ui.LICENSE.txt' : dir + '/' + file);
    } catch {
      throw new Error(`Cannot read ${path} metadata or ${path}/${file}. Check the locked install.`);
    }
    const matches = vendor
      ? sha256(metadata) === vendor[1]
      : pkg?.version === version && (alias ? pinned?.name : pinned?.name ?? name) === name &&
        pinned?.license === pkg.license;
    if (!matches || pkg?.name !== name || pinned?.version !== version || sha256(text) !== digest) {
      throw new Error(`Review ${path}/${file} and its version in lib/notices.mjs.`);
    }
    integrity.set(root, [pinned.integrity, pinned.license ?? null]);
    const origin = vendor ? `${name} (vendored in next@${version}, ${path})` : `${name}@${version}`;
    const label = `${origin} / ${file}`;
    if (!ranges) {
      add(label, text);
    } else {
      // Latin-1 maps each byte to one character. Keep line endings and omit trailing executable code.
      const lines = text.toString('latin1').split(/(?<=\n)/);
      for (const [first, last] of ranges) {
        const credit = extractCredit(lines, first, last, label);
        add(`${label} lines ${first}-${last}`, Buffer.from(credit, 'latin1'));
      }
    }
  }
  for (const [label, file, digest] of bundled) {
    let bytes;
    try {
      bytes = read(file);
    } catch {
      throw new Error(`Cannot read ${file} for ${label}.`);
    }
    if (sha256(bytes) !== digest) throw new Error(`Review ${file} for ${label}.`);
    add(label, bytes);
  }
  // Pin only the reviewed lock entries, independent of unrelated build dependencies.
  const entries = [...integrity].sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0);
  if (sha256(JSON.stringify(entries)) !==
      '5b9dcc67737a66afcb75672526cc830b81b251f982d0f4cfcdb4ca553c28fc4f') {
    throw new Error('Review website notice package integrity in package-lock.json.');
  }
  const parts = [Buffer.from(`Third-party notices for the hostbox website

Source code for elkjs 0.12.2 is available at
https://github.com/kieler/elkjs/tree/4ef2a1def157aab8a5ba6ae0807f888c982f8f7d
This revision includes the source, build scripts and generated lib/elk.bundled.js.
The elkjs release identifies Eclipse Layout Kernel 0.12.2 as its basis.
Obtain that release's source at
https://github.com/eclipse-elk/elk/tree/cd287dc28adc79628ebaaee93d4e47b9e54f4622

For the upstream build, check out these revisions in sibling directories
named elkjs and elk. Follow the Building section of elkjs/README.md.
From elkjs, run npm install and then npm run build. The build uses a
snapshot compiler, so dependency resolution and output may vary.
`)];
  for (const { labels, text } of groups.values()) {
    parts.push(Buffer.from('\n' + labels.join('\n') + '\n\n'), text);
  }
  return Buffer.concat(parts);

  function add(label, text) {
    const key = sha256(text);
    if (!groups.has(key)) groups.set(key, { labels: [], text });
    groups.get(key).labels.push(`--- ${label} ---`);
  }
}

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

export function verifyNotices(bytes, home, base) {
  if (!bytes.equals(notices())) throw new Error('The exported notices.txt differs from the reviewed inputs.');
  if (!home.includes(`href="${base}/notices.txt"`)) throw new Error('Missing home link to notices.txt.');
}
