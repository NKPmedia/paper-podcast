# Vendored graph libraries

Browser builds of the libraries behind the `/graph` page, served locally (no CDN) so the installed app works
offline. Both are MIT licensed; the licence texts are next to the files.

| File | Package | Version | Source |
| --- | --- | --- | --- |
| `cytoscape.min.js` | [cytoscape](https://www.npmjs.com/package/cytoscape) (`dist/cytoscape.min.js`) | 3.35.1 | npm registry |
| `cytoscape-dagre.min.js` | [cytoscape-dagre](https://www.npmjs.com/package/cytoscape-dagre) (`dist/cytoscape-dagre.min.js`) | 4.1.0 | npm registry |

`cytoscape-dagre` 4.1.0 bundles its own copy of the dagre layout library (MIT, `LICENSE.dagre`), so no separate
dagre build is needed.

Obtained with `npm pack <package>@<version>` and copied unchanged. Load order: cytoscape, then cytoscape-dagre
(the plugin registers its `dagre` layout when it finds the global `cytoscape`).
To update, replace the files, change the versions here and in the service worker's cache list.
