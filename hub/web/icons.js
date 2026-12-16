// 外框使用的线性图标和盾章。路径是本地常量，接口数据不参与 SVG 绘制。
const NS = 'http://www.w3.org/2000/svg';

function element(tag, attributes) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

const paths = {
  home: 'M3.5 4.5h17v15h-17z M4 10h16 M10 10v9',
  versions: 'M12 3 21 8l-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5',
  items: 'M9 6h11 M9 12h11 M9 18h11 M3 5h2v2H3z M3 11h2v2H3z M3 17h2v2H3z',
  issues: 'M12 3 2.5 20h19z M12 10v4.5 M12 17.4v.2',
  pipelines: 'M3 4h5v5H3z M16 4h5v5h-5z M16 15h5v5h-5z M8 6.5h8 M10.5 6.5v9a2 2 0 0 0 2 2H16',
  skills: 'M12 6c-3-2-6-2.5-9-2v14c3-.5 6 0 9 2 3-2 6-2.5 9-2V4c-3-.5-6 0-9 2z M12 6v14',
  members: 'M15 8a3 3 0 1 1-6 0 3 3 0 0 1 6 0z M5.5 20v-1a6.5 6.5 0 0 1 13 0v1 M18 5.5a2.8 2.8 0 0 1 0 5.5 M20 14a5 5 0 0 1 2.1 4 M6 5.5a2.8 2.8 0 0 0 0 5.5 M4 14a5 5 0 0 0-2.1 4',
  connect: 'M8 3v4 M16 3v4 M5.5 7h13v2.5a6.5 6.5 0 0 1-13 0z M12 16v5',
  relay: 'M2 4h5l5 6 5-6h5M2 12h5l5 6 5-6h5M2 20h5',
  person: 'M15.5 8a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0z M5 20a7 7 0 0 1 14 0',
  agent: 'M12 2 21 7v10l-9 5-9-5V7z M8 10l4-2 4 2v4l-4 2-4-2z',
  machine: 'M3 4.5h18v13H3z M12 17.5V21 M8 21h8',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z M12 6.5v6l4 2',
  arrow: 'M4 12h15 M13 6l6 6-6 6',
  back: 'M20 12H4 M10 6l-6 6 6 6',
  link: 'M10 14l4-4 M8.5 15.5l-1 1a3.5 3.5 0 0 1-5-5l4-4a3.5 3.5 0 0 1 5 0 M15.5 8.5l1-1a3.5 3.5 0 0 1 5 5l-4 4a3.5 3.5 0 0 1-5 0',
  bookmark: 'M6 3.5h12v17l-6-4-6 4z',
  chevron: 'm9 5 7 7-7 7',
  plus: 'M12 5v14 M5 12h14',
  review: 'M8 4h11v16H5V7z M8 4v4H5 M8 13l3 3 5-6',
  exit: 'M10 4H4v16h6 M9 12h12 M16 7l5 5-5 5',
  menu: 'M3 6h18 M3 12h18 M3 18h18',
  board: 'M3 4h5v13H3z M10 4h5v8h-5z M17 4h4v11h-4z',
  calendar: 'M3 5h18v16H3z M3 10h18 M8 3v4 M16 3v4',
  roadmap: 'M3 3v17h18 M6 7h6 M10 12h6 M14 17h6',
  cards: 'M3 3h8v8H3z M14 3h7v8h-7z M3 14h8v7H3z M14 14h7v7h-7z',
  filter: 'M3 5h18 M6 10h12 M9 15h6 M11 20h2',
  columns: 'M3 5h18v14H3z M10 5v14 M16 5v14',
  blocked: 'M12 3 3 20h18z M12 9v5 M12 16v1',
  settings: 'M3 7h4m5 0h9M3 17h10m5 0h3 M9.5 4.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z M15.5 14.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z',
  close: 'm5 5 14 14 M19 5 5 19',
  external: 'M13 4h7v7 M20 4 10 14 M9 5H4v15h15v-5',
  search: 'M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0z M20 20l-4.4-4.4',
  moon: 'M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z',
  sun: 'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0z M12 2v2 M12 20v2 M2 12h2 M20 12h2 M4.9 4.9l1.4 1.4 M17.7 17.7l1.4 1.4 M4.9 19.1l1.4-1.4 M17.7 6.3l1.4-1.4',
};

export function icon(name, size = 20) {
  const svg = element('svg', {
    class: 'ui-symbol', width: size, height: size, viewBox: '0 0 24 24',
    fill: 'none', stroke: 'currentColor', 'stroke-width': '1.65',
    'stroke-linejoin': 'round', 'stroke-linecap': 'round', 'aria-hidden': 'true', focusable: 'false',
  });
  svg.append(element('path', {d: paths[name]}));
  return svg;
}

export function shieldMark() {
  const svg = element('svg', {
    class: 'shield-mark', width: '38', height: '42', viewBox: '0 0 40 44',
    fill: 'none', 'aria-hidden': 'true', focusable: 'false',
  });
  svg.append(
    element('path', {d: 'M20 1 37 8v12c0 9-7 17-17 23C10 37 3 29 3 20V8z', fill: '#f2f2f2'}),
    element('path', {d: 'M20 4v35c8-6 14-13 14-20V10z', fill: '#bcbcbc'}),
    element('path', {d: 'm20 6 2.1 9.5L32 18l-9.6 2.7L20 33l-2.6-12.3L8 18l9.8-2.5z', fill: '#181818'}),
  );
  return svg;
}

// 登录页的制图底稿，以盾形的轮廓和四角星为中心。
export function shieldDrawing() {
  const svg = element('svg', {
    class: 'shield-drawing', viewBox: '0 0 420 420', fill: 'none',
    'aria-hidden': 'true', focusable: 'false',
  });
  const line = (d, stroke, width = 1) => element('path', {d, stroke, 'stroke-width': width});
  svg.append(
    line('M0 128h420 M0 210h420 M0 292h420 M94 0v420 M210 0v420 M326 0v420 M0 36l420 348 M420 36 0 384', '#383838'),
    line('m210 35 138 55v104c0 72-57 135-138 184C129 329 72 266 72 194V90z', '#565656'),
    line('m210 58 116 47v89c0 63-47 114-116 159C141 308 94 257 94 194v-89z', '#aaa', 1.5),
    line('m210 91 87 36v68c0 49-37 91-87 126-50-35-87-77-87-126v-68z', '#565656'),
    element('path', {d: 'm210 114 13 58 60 15-59 16-14 75-16-75-57-16 60-15z', fill: '#dedede'}),
    line('M202 35h16 M210 27v16 M64 90h16 M72 82v16 M340 90h16 M348 82v16 M202 378h16 M210 370v16', '#bababa', 1.5),
  );
  return svg;
}
