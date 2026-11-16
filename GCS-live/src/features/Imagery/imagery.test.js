/**
 * @file Tests of the Jetson download and the saved-image gallery of the camera
 * panel: the real reducer, message client and panel props, with a fake message
 * hub. The GCS has no test runner or DOM library, so these use Node's built-in
 * runner and render to static markup. From the `GCS-live` folder:
 *
 *   npx tsc src/features/Imagery/imagery.test.js src/features/Imagery/selector.js \
 *     src/views/camera/CameraPanel.jsx --allowJs --noCheck --jsx react --outDir build/tests-imagery --rootDir src \
 *     --module commonjs --target es2022 --moduleResolution node --skipLibCheck --esModuleInterop
 *   node --test build/tests-imagery/features/Imagery/imagery.test.js
 */

/* eslint-disable @typescript-eslint/no-floating-promises */

const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
const { beforeEach, describe, it } = require('node:test');

const { configureStore } = require('@reduxjs/toolkit');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

const buildRoot = path.resolve(__dirname, '../..');
const sourceRoot = path.resolve(buildRoot, '../../src');

const environment = {
  connected: true,
  uavIds: ['07'],
  protocol: 'ws',
  serverUrl: 'http://192.168.2.10:5000',
  mapCacheUrl: 'http://192.168.2.10:5000',
};

const stubs = {
  '~/features/servers/selectors': {
    isConnected: () => environment.connected,
    getServerProtocolWithDefaultWS: () => environment.protocol,
    getServerUrl: () => environment.serverUrl,
    getMapCacheUrl: () => environment.mapCacheUrl,
  },
  '~/features/servers/types': { Protocol: { TCP: 'tcp', WS: 'ws' } },
  '~/features/uavs/selectors': {
    getSelectedUAVIds: () => environment.uavIds,
  },
  '~/message-hub': { imageryClient: undefined },
};

const originalLoad = Module._load;
Module._load = function (request, ...rest) {
  if (request.endsWith('.css')) {
    return {};
  }

  if (stubs[request]) {
    return stubs[request];
  }

  return originalLoad.call(
    this,
    request.startsWith('~/') ? path.join(buildRoot, request.slice(2)) : request,
    ...rest
  );
};

const { createImageryClient } = require('./client');
const reducer = require('./slice').default;
const { setSavedImages } = require('./slice');
const CameraPanelView = require('../../views/camera/CameraPanelView').default;
const {
  mapStateToProps,
  mergeProps,
} = require('../../views/camera/CameraPanel');

const LONG_NAME =
  'UAV5_0_10_12.9263778_80.05338619999999_53.936_277.54303984883046_4.950380664660433_7.383642813553469_1_843.0_439.5_12.925295477_80.052371118.jpg';

const image = (uavId, filename, size = 2048) => ({
  filename,
  size,
  modified: 1_794_207_157_000,
  url: `/jetson_images/${uavId}/${encodeURIComponent(filename)}`,
});

const progress = (fields) => ({
  type: 'X-JETSON-DOWNLOAD-PROGRESS',
  uavId: '07',
  status: 'downloading',
  filename: null,
  imageStatus: null,
  completed: 0,
  total: 0,
  downloaded: 0,
  skipped: 0,
  failed: 0,
  error: null,
  updatedAt: 1000,
  ...fields,
});

const savedList = (images = {}) => ({
  type: 'X-JETSON-SAVED-LIST-RESP',
  images,
});

const downloadResponse = (fields) => ({
  type: 'X-JETSON-DOWNLOAD-RESP',
  started: [],
  alreadyRunning: [],
  rejected: {},
  ...fields,
});

/** Stands in for the message hub. A reply can be a body or a function. */
function createFakeHub(replies = {}) {
  const hub = {
    sent: [],
    replies: {
      'X-JETSON-SAVED-LIST-REQ': savedList(),
      'X-JETSON-DOWNLOAD-STATUS-REQ': {
        type: 'X-JETSON-DOWNLOAD-STATUS-RESP',
        downloads: {},
      },
      'X-JETSON-DOWNLOAD-REQ': (body) =>
        downloadResponse({ started: body.ids }),
      ...replies,
    },
    async sendMessage(body) {
      hub.sent.push(body);
      const reply = hub.replies[body.type];
      return { body: typeof reply === 'function' ? await reply(body) : reply };
    },
    typesSent: () => hub.sent.map((body) => body.type),
  };
  return hub;
}

function setup(replies) {
  const hub = createFakeHub(replies);
  const store = configureStore({ reducer: { imagery: reducer } });
  const client = createImageryClient(hub, store.dispatch);
  stubs['~/message-hub'].imageryClient = client;

  const props = () =>
    mergeProps(mapStateToProps(store.getState()), {
      dispatch: store.dispatch,
    });

  return {
    hub,
    store,
    client,
    props,
    html: () =>
      renderToStaticMarkup(React.createElement(CameraPanelView, props())),
    tree: () => expand(React.createElement(CameraPanelView, props())),
  };
}

/** Yields every element below a node, expanding the components of the panel. */
function* expand(node) {
  if (Array.isArray(node)) {
    for (const child of node) {
      yield* expand(child);
    }
  } else if (React.isValidElement(node)) {
    if (typeof node.type === 'function') {
      yield* expand(node.type(node.props));
    } else {
      yield node;
      yield* expand(node.props.children);
    }
  }
}

function textOf(node) {
  if (typeof node === 'string' || typeof node === 'number') {
    return String(node);
  }

  if (Array.isArray(node)) {
    return node.map((child) => textOf(child)).join('');
  }

  return React.isValidElement(node) ? textOf(node.props.children) : '';
}

function findButton(ui, label) {
  return [...ui.tree()].find(
    (element) => element.props.onClick && textOf(element) === label
  );
}

function cards(ui) {
  return [...ui.tree()].filter(
    (element) =>
      typeof element.props.className === 'string' &&
      element.props.className.startsWith('img-card')
  );
}

const isSelected = (card) => card.props.className.includes('selected');

async function loadGallery(ui, images) {
  ui.hub.replies['X-JETSON-SAVED-LIST-REQ'] = savedList(images);
  await ui.client.refreshSavedImages();
}

beforeEach(() => {
  Object.assign(environment, {
    connected: true,
    uavIds: ['07'],
    protocol: 'ws',
    serverUrl: 'http://192.168.2.10:5000',
    mapCacheUrl: 'http://192.168.2.10:5000',
  });
});

describe('Download Images button', () => {
  it('sends one selected UAV', async () => {
    const ui = setup();
    findButton(ui, 'Download Images').props.onClick();
    await ui.client.synchronize();

    assert.deepEqual(ui.hub.sent[0], {
      type: 'X-JETSON-DOWNLOAD-REQ',
      ids: ['07'],
    });
  });

  it('sends every selected UAV in one request', async () => {
    environment.uavIds = ['07', '08', '09'];
    const ui = setup();
    await ui.props().onDownload();
    await Promise.resolve();

    const requests = ui.hub.sent.filter(
      (body) => body.type === 'X-JETSON-DOWNLOAD-REQ'
    );
    assert.deepEqual(requests, [
      { type: 'X-JETSON-DOWNLOAD-REQ', ids: ['07', '08', '09'] },
    ]);
  });

  it('shows the started, already running and rejected UAVs', async () => {
    environment.uavIds = ['07', '08', '09'];
    const ui = setup({
      'X-JETSON-DOWNLOAD-REQ': downloadResponse({
        started: ['07'],
        alreadyRunning: ['08'],
        rejected: {
          '09': {
            code: 'not_configured',
            message: 'No Jetson is configured for UAV 09',
          },
        },
      }),
    });

    await ui.client.requestDownload(environment.uavIds);

    const html = ui.html();
    assert.match(html, /Started: 07/);
    assert.match(html, /Already downloading: 08/);
    assert.match(html, /Rejected: 09 - No Jetson is configured for UAV 09/);
  });

  it('is disabled without a selected UAV', () => {
    environment.uavIds = [];
    const ui = setup();
    assert.equal(findButton(ui, 'Download Images').props.disabled, true);
    assert.match(ui.html(), /Select one or more UAVs/);
  });

  it('is disabled while disconnected', () => {
    environment.connected = false;
    const ui = setup();
    assert.equal(findButton(ui, 'Download Images').props.disabled, true);
    assert.match(ui.html(), /Not connected to the server/);
  });

  it('is disabled while a request is pending', async () => {
    let answer;
    const ui = setup({
      'X-JETSON-DOWNLOAD-REQ': () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    });

    const request = ui.client.requestDownload(['07']);
    assert.equal(findButton(ui, 'Download Images').props.disabled, true);
    assert.match(ui.html(), /Requesting download/);

    answer(downloadResponse({ started: ['07'] }));
    await request;
    assert.equal(findButton(ui, 'Download Images').props.disabled, false);
  });

  it('shows a request refused by the server', async () => {
    const ui = setup({
      'X-JETSON-DOWNLOAD-REQ': { type: 'ACK-NAK', reason: 'No handler' },
    });

    await ui.client.requestDownload(['07']);

    assert.match(ui.html(), /Download request failed: No handler/);
  });

  it('shows a request that got no answer', async () => {
    const ui = setup({
      'X-JETSON-DOWNLOAD-REQ'() {
        throw new Error('Response timed out');
      },
    });

    await ui.client.requestDownload(['07']);

    assert.match(ui.html(), /Download request failed: Response timed out/);
  });

  it('never starts a download without a click', async () => {
    const ui = setup();
    await ui.client.synchronize();
    ui.client.handleDownloadProgress(progress({ status: 'completed' }));
    await ui.client.refreshSavedImages();

    assert.ok(!ui.hub.typesSent().includes('X-JETSON-DOWNLOAD-REQ'));
  });

  it('never contacts a Jetson from the browser', () => {
    for (const file of [
      'views/camera/CameraPanel.jsx',
      'views/camera/CameraPanelView.jsx',
      'features/Imagery/client.ts',
    ]) {
      const source = fs.readFileSync(path.join(sourceRoot, file), 'utf8');
      assert.doesNotMatch(source, /fetch\(|127\.0\.0\.1|get_image/, file);
    }
  });
});

describe('download progress', () => {
  it('shows every field of a running download', () => {
    const ui = setup();
    ui.client.handleDownloadProgress(
      progress({
        filename: LONG_NAME,
        imageStatus: 'downloaded',
        completed: 4,
        total: 9,
        downloaded: 2,
        skipped: 1,
        failed: 1,
      })
    );

    const html = ui.html();
    const cells = [...html.matchAll(/<td[^>]*>(.*?)<\/td>/g)].map(
      (match) => match[1]
    );
    assert.deepEqual(cells.slice(0, 7), [
      '07',
      'Downloading',
      LONG_NAME,
      '4 / 9',
      '2',
      '1',
      '1',
    ]);
  });

  it('shows the status and error of a failed download', () => {
    const ui = setup();
    ui.client.handleDownloadProgress(
      progress({
        status: 'failed',
        error: {
          code: 'jetson_offline',
          message: 'Cannot reach the Jetson at http://10.0.0.7:8000',
          filename: null,
        },
      })
    );

    const html = ui.html();
    assert.match(html, /<td[^>]*>Failed<\/td>/);
    assert.match(html, /Cannot reach the Jetson at http:\/\/10\.0\.0\.7:8000/);
  });

  it('shows a batch that completed with errors', () => {
    const ui = setup();
    ui.client.handleDownloadProgress(
      progress({
        status: 'completed_with_errors',
        completed: 2,
        total: 2,
        downloaded: 1,
        failed: 1,
        error: {
          code: 'not_found',
          message: 'missing.jpg is not on the Jetson',
          filename: 'missing.jpg',
        },
      })
    );

    const html = ui.html();
    assert.match(html, /Completed with errors/);
    assert.match(html, /missing\.jpg is not on the Jetson/);
  });

  it('keeps one row per UAV in numeric order', () => {
    const ui = setup();
    for (const uavId of ['10', '2', '07']) {
      ui.client.handleDownloadProgress(progress({ uavId }));
    }

    ui.client.handleDownloadProgress(progress({ uavId: '2', completed: 1 }));

    assert.deepEqual(
      ui.props().downloads.map((download) => download.uavId),
      ['2', '07', '10']
    );
    assert.equal(ui.props().downloads[0].completed, 1);
  });

  it('ignores an update older than the current state', () => {
    const ui = setup();
    ui.client.handleDownloadProgress(
      progress({ status: 'completed', updatedAt: 2000 })
    );
    ui.client.handleDownloadProgress(
      progress({ status: 'downloading', updatedAt: 1500 })
    );

    assert.equal(ui.props().downloads[0].status, 'completed');
  });

  it('accepts a new batch even if the server clock went back', () => {
    const ui = setup();
    ui.client.handleDownloadProgress(
      progress({ status: 'completed', updatedAt: 2000 })
    );
    ui.client.handleDownloadProgress(
      progress({ status: 'listing', updatedAt: 1000 })
    );

    assert.equal(ui.props().downloads[0].status, 'listing');
  });

  it('ignores malformed notifications', () => {
    const ui = setup();
    const { warn } = console;
    console.warn = () => {};
    try {
      for (const body of [undefined, null, 'x', {}, { uavId: '07' }]) {
        ui.client.handleDownloadProgress(body);
      }
    } finally {
      console.warn = warn;
    }

    assert.deepEqual(ui.props().downloads, []);
    assert.deepEqual(ui.hub.sent, []);
  });

  for (const status of ['completed', 'completed_with_errors', 'failed']) {
    it(`refreshes the gallery when a batch ends as ${status}`, async () => {
      const ui = setup({
        'X-JETSON-SAVED-LIST-REQ': savedList({
          '07': [image('07', 'new.jpg')],
        }),
      });

      ui.client.handleDownloadProgress(progress({ status }));
      await new Promise((resolve) => {
        setImmediate(resolve);
      });

      assert.deepEqual(ui.hub.typesSent(), ['X-JETSON-SAVED-LIST-REQ']);
      assert.equal(ui.props().images[0].filename, 'new.jpg');
    });
  }

  for (const status of ['listing', 'downloading']) {
    it(`does not refresh the gallery while ${status}`, () => {
      const ui = setup();
      ui.client.handleDownloadProgress(progress({ status }));
      assert.deepEqual(ui.hub.sent, []);
    });
  }
});

describe('connection and reconnection', () => {
  it('asks for the download status and the saved images', async () => {
    const ui = setup();
    await ui.client.synchronize();

    assert.deepEqual(ui.hub.typesSent().sort(), [
      'X-JETSON-DOWNLOAD-STATUS-REQ',
      'X-JETSON-SAVED-LIST-REQ',
    ]);
  });

  it('is wired to the connection tasks and the notification', () => {
    const manager = fs.readFileSync(
      path.join(sourceRoot, 'components/ServerConnectionManager.jsx'),
      'utf8'
    );
    assert.match(manager, /imageryClient\.synchronize\(\)/);

    const hub = fs.readFileSync(
      path.join(sourceRoot, 'message-hub.js'),
      'utf8'
    );
    assert.match(hub, /'X-JETSON-DOWNLOAD-PROGRESS':/);
  });

  it('restores the progress of a running download', async () => {
    const ui = setup({
      'X-JETSON-DOWNLOAD-STATUS-REQ': {
        type: 'X-JETSON-DOWNLOAD-STATUS-RESP',
        downloads: {
          '07': {
            ...progress({ completed: 3, total: 8, filename: 'c.jpg' }),
            type: undefined,
          },
        },
      },
    });

    await ui.client.synchronize();

    const [download] = ui.props().downloads;
    assert.equal(download.status, 'downloading');
    assert.equal(download.completed, 3);
    assert.equal(download.total, 8);
    assert.match(ui.html(), /3 \/ 8/);
  });

  it('forgets downloads the server no longer knows about', async () => {
    const ui = setup();
    ui.client.handleDownloadProgress(progress({}));

    await ui.client.requestDownloadStatus();

    assert.deepEqual(ui.props().downloads, []);
  });

  it('does not let an older status replace a newer update', async () => {
    const ui = setup({
      'X-JETSON-DOWNLOAD-STATUS-REQ': {
        downloads: { '07': progress({ completed: 1, updatedAt: 1000 }) },
      },
    });
    ui.client.handleDownloadProgress(
      progress({ completed: 2, updatedAt: 2000 })
    );

    await ui.client.requestDownloadStatus();

    assert.equal(ui.props().downloads[0].completed, 2);
  });

  it('survives a server without the extension', async () => {
    const nak = { type: 'ACK-NAK', reason: 'No handler' };
    const ui = setup({
      'X-JETSON-DOWNLOAD-STATUS-REQ': nak,
      'X-JETSON-SAVED-LIST-REQ': nak,
    });
    const { warn } = console;
    console.warn = () => {};
    try {
      await ui.client.synchronize();
    } finally {
      console.warn = warn;
    }

    assert.deepEqual(ui.props().images, []);
    assert.match(ui.html(), /Could not load the saved images: No handler/);
  });

  it('warns that the progress may be stale while disconnected', () => {
    const ui = setup();
    ui.client.handleDownloadProgress(progress({}));
    environment.connected = false;

    assert.match(ui.html(), /may be out of date/);
  });

  it('is not saved to persistent storage', () => {
    const source = fs.readFileSync(
      path.join(sourceRoot, 'store/index.js'),
      'utf8'
    );
    const blacklist = /blacklist: \[(.*?)]/s.exec(source)[1];
    assert.match(blacklist, /'imagery'/);
  });
});

describe('saved image gallery', () => {
  it('shows the thumbnail, filename, UAV and size of each image', async () => {
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', LONG_NAME, 2048)] });

    const html = ui.html();
    assert.ok(html.includes(`>${LONG_NAME}</p>`), html);
    assert.match(html, /UAV 07 - 2\.05 kB/);
    assert.ok(
      html.includes(
        `src="http://192.168.2.10:5000/jetson_images/07/${LONG_NAME}"`
      ),
      html
    );
  });

  it('loads thumbnails through Xag-Server only', async () => {
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', 'a.jpg')] });

    const html = ui.html();
    assert.doesNotMatch(html, /127\.0\.0\.1:8000|get_image/);
  });

  it('keeps the encoding of the server URL', async () => {
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', 'x y-1.jpg')] });

    assert.ok(ui.html().includes('/jetson_images/07/x%20y-1.jpg"'));
  });

  it('uses the HTTP address on a TCP connection', async () => {
    environment.protocol = 'tcp';
    environment.serverUrl = 'http://192.168.2.10:5001';
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', 'a.jpg')] });

    const html = ui.html();
    assert.ok(html.includes('src="http://192.168.2.10:5000/jetson_images/'));
  });

  it('shows no broken address without a server', async () => {
    environment.serverUrl = undefined;
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', 'a.jpg')] });

    assert.doesNotMatch(ui.html(), /src=/);
  });

  it('does not read coordinates out of the filename', async () => {
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', LONG_NAME)] });

    assert.doesNotMatch(ui.html(), /Home:/);
    assert.deepEqual(Object.keys(ui.props().images[0]).sort(), [
      'filename',
      'key',
      'modified',
      'size',
      'uavId',
      'url',
    ]);
  });

  it('stays available when the Jetson is offline', async () => {
    const offline = {
      code: 'jetson_offline',
      message: 'Cannot reach the Jetson',
      filename: null,
    };
    const ui = setup({
      'X-JETSON-SAVED-LIST-REQ': savedList({ '07': [image('07', 'a.jpg')] }),
      'X-JETSON-DOWNLOAD-STATUS-REQ': {
        downloads: { '07': progress({ status: 'failed', error: offline }) },
      },
    });

    await ui.client.synchronize();

    const html = ui.html();
    assert.equal(cards(ui).length, 1);
    assert.match(html, /Failed/);
    assert.match(html, /Cannot reach the Jetson/);
    assert.doesNotMatch(html, /Could not load the saved images/);
  });

  it('keeps the images visible when a refresh fails', async () => {
    const ui = setup();
    await loadGallery(ui, { '07': [image('07', 'a.jpg')] });
    ui.hub.replies['X-JETSON-SAVED-LIST-REQ'] = () => {
      throw new Error('Response timed out');
    };

    await ui.client.refreshSavedImages();

    assert.equal(cards(ui).length, 1);
    assert.match(ui.html(), /Could not load the saved images: Response/);
  });

  it('refreshes on request', async () => {
    const ui = setup();
    await loadGallery(ui, {});
    ui.hub.replies['X-JETSON-SAVED-LIST-REQ'] = savedList({
      '08': [image('08', 'b.jpg')],
    });

    await findButton(ui, 'Refresh').props.onClick();
    await new Promise((resolve) => {
      setImmediate(resolve);
    });

    assert.equal(cards(ui).length, 1);
  });

  it('applies only the newest of overlapping refreshes', async () => {
    const answers = [];
    const ui = setup({
      'X-JETSON-SAVED-LIST-REQ': () =>
        new Promise((resolve) => {
          answers.push(resolve);
        }),
    });

    const first = ui.client.refreshSavedImages();
    const second = ui.client.refreshSavedImages();
    answers[1](savedList({ '07': [image('07', 'new.jpg')] }));
    await second;
    answers[0](savedList({ '07': [image('07', 'old.jpg')] }));
    await first;

    assert.equal(ui.props().images[0].filename, 'new.jpg');
    assert.equal(ui.props().gallery.loading, false);
  });

  it('skips malformed entries and rejects off-server URLs', async () => {
    const ui = setup();
    await loadGallery(ui, {
      '07': [
        image('07', 'good.jpg'),
        { filename: 'no-url.jpg' },
        { filename: 'evil.jpg', url: 'http://evil.test/x.jpg' },
        { filename: 'evil2.jpg', url: '//evil.test/x.jpg' },
        null,
      ],
    });

    assert.deepEqual(
      ui.props().images.map((item) => item.filename),
      ['good.jpg']
    );
  });

  it('explains an empty gallery', async () => {
    const ui = setup();
    await loadGallery(ui, {});

    assert.match(ui.html(), /No saved images yet/);
    assert.equal(findButton(ui, 'Select All'), undefined);
  });

  it('shows that the gallery is loading', () => {
    const ui = setup({
      'X-JETSON-SAVED-LIST-REQ': () => new Promise(() => {}),
    });
    ui.client.refreshSavedImages();

    assert.match(ui.html(), /Loading saved images/);
    assert.equal(findButton(ui, 'Refresh').props.disabled, true);
  });

  it('asks to connect when disconnected with an empty gallery', () => {
    environment.connected = false;
    assert.match(setup().html(), /Connect to the server/);
  });
});

describe('image selection', () => {
  const twoUavs = {
    '07': [image('07', 'same.jpg')],
    '08': [image('08', 'same.jpg')],
  };

  it('uses uavId/filename as the key', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);

    assert.deepEqual(
      ui.props().images.map((item) => item.key),
      ['07/same.jpg', '08/same.jpg']
    );
  });

  it('selects the same filename of two UAVs separately', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);

    cards(ui)[1].props.onClick();

    assert.deepEqual(ui.props().selectedImages, ['08/same.jpg']);
    assert.deepEqual(cards(ui).map(isSelected), [false, true]);
    assert.match(ui.html(), /1 selected/);
  });

  it('toggles an image off again', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);

    cards(ui)[0].props.onClick();
    cards(ui)[0].props.onClick();

    assert.deepEqual(ui.props().selectedImages, []);
  });

  it('selects and deselects all', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);

    findButton(ui, 'Select All').props.onClick();
    assert.deepEqual(cards(ui).map(isSelected), [true, true]);
    assert.match(ui.html(), /2 selected/);

    findButton(ui, 'Deselect All').props.onClick();
    assert.deepEqual(cards(ui).map(isSelected), [false, false]);
    assert.ok(findButton(ui, 'Select All'));
  });

  it('selects the rest with Select All after a partial selection', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);

    cards(ui)[0].props.onClick();
    findButton(ui, 'Select All').props.onClick();

    assert.equal(ui.props().selectedImages.length, 2);
  });

  it('keeps the selection across a refresh', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);
    cards(ui)[0].props.onClick();

    await ui.client.refreshSavedImages();

    assert.deepEqual(ui.props().selectedImages, ['07/same.jpg']);
  });

  it('drops the selection of images that are gone', async () => {
    const ui = setup();
    await loadGallery(ui, twoUavs);
    findButton(ui, 'Select All').props.onClick();

    await loadGallery(ui, { '08': [image('08', 'same.jpg')] });

    assert.deepEqual(ui.props().selectedImages, ['08/same.jpg']);
  });

  it('drops a selection restored from the old persisted format', () => {
    const state = {
      ...reducer(undefined, { type: 'init' }),
      selectedImages: ['old-name.jpg'],
    };

    const next = reducer(state, setSavedImages([]));

    assert.deepEqual(next.selectedImages, []);
  });
});
