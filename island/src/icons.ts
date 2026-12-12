const paths: Record<string, string> = {
  phone: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
  pin: '<path d="m8 3 8 0-1 6 4 4v2H5v-2l4-4ZM12 15v7"/>',
  projects: '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
  settings: '<path d="m9 3-1 3-3 1v4l-2 1 2 2v4l3 1 1 2h6l1-2 3-1v-4l2-2-2-1V7l-3-1-1-3Z"/><circle cx="12" cy="12" r="3"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  folder: '<path d="M3 8V5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1Z"/>',
  arrow: '<path d="M7 17 17 7M7 7h10v10"/>',
  app: '<rect x="3" y="3" width="18" height="18" rx="5"/><path d="M8 9h8M8 15h4"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6M14 11v6"/>',
  edit: '<path d="m4 16 12-12 4 4L8 20l-5 1ZM13 7l4 4"/>',
  up: '<path d="m6 14 6-6 6 6"/>',
  down: '<path d="m6 10 6 6 6-6"/>',
  grip: '<circle cx="9" cy="6" r="1"/><circle cx="15" cy="6" r="1"/><circle cx="9" cy="12" r="1"/><circle cx="15" cy="12" r="1"/><circle cx="9" cy="18" r="1"/><circle cx="15" cy="18" r="1"/>',
  back: '<path d="m14 6-6 6 6 6"/>',
  power: '<path d="M12 3v9M6 6a9 9 0 1 0 12 0"/>',
  refresh: '<path d="M20 10a8 8 0 1 0-1 7M20 4v6h-6"/>',
  battery: '<rect x="2" y="6" width="18" height="12" rx="3"/><path d="M22 10v4"/>',
  music: '<path d="M9 18V5l11-2v13M9 8l11-2"/><ellipse cx="6" cy="18" rx="3" ry="3"/><ellipse cx="17" cy="16" rx="3" ry="3"/>',
  play: '<path d="m9 5 11 7-11 7Z" fill="currentColor" stroke="none"/>',
  pause: '<path d="M9 5v14M16 5v14" stroke-width="3"/>',
  previous: '<path d="m18 5-10 7 10 7Z" fill="currentColor" stroke="none"/><path d="M5 5v14"/>',
  next: '<path d="m6 5 10 7-10 7Z" fill="currentColor" stroke="none"/><path d="M19 5v14"/>',
};
export function icon(name: string): SVGElement {
  const holder = document.createElement('span');
  // Markup comes exclusively from the fixed original icon dictionary above.
  holder.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name] ?? paths.app}</svg>`;
  return holder.firstElementChild as SVGElement;
}

export function character(): HTMLElement {
  const orb = document.createElement('div');
  orb.className = 'character';
  orb.setAttribute('role', 'img');
  orb.setAttribute('aria-label', 'Mochi, an amber orb');
  orb.innerHTML = `<svg viewBox="0 0 64 64" aria-hidden="true">
    <defs><radialGradient id="orb-light" cx="38%" cy="28%" r="78%"><stop stop-color="var(--sky-highlight, var(--orb-highlight))"/><stop offset=".5" stop-color="var(--sky-core, var(--accent))"/><stop offset="1" stop-color="var(--sky-edge, var(--orb-edge))"/></radialGradient></defs>
    <g class="orb-body"><path d="M8 36C6 20 15 9 30 8c16-2 28 9 27 25-1 16-11 23-25 23C18 57 9 51 8 36Z" fill="url(#orb-light)"/>
    <ellipse cx="23" cy="17" rx="8" ry="3" transform="rotate(-20 23 17)" fill="white" opacity=".24"/>
    <g class="eyes"><ellipse cx="25" cy="32" rx="2.4" ry="3.4"/><ellipse cx="41" cy="32" rx="2.4" ry="3.4"/></g>
    <ellipse cx="19" cy="38" rx="3.5" ry="1.5" fill="var(--orb-cheek)" opacity=".3"/><ellipse cx="47" cy="38" rx="3.5" ry="1.5" fill="var(--orb-cheek)" opacity=".3"/>
    <path class="mochi-smile" d="M29 40q4 5 8 0"/><path class="mochi-worry" d="M30 42q3-3 6 0"/>
    <ellipse class="mochi-yawn" cx="33" cy="41" rx="2.5" ry="3.2" fill="var(--orb-eye)"/>
    <path class="mochi-sweat" d="M50 19q-6 7-1 8 5 0 1-8Z" fill="#b8dfe8"/>
    <path class="mochi-hand" d="M49 43q-1-6 2-9 3-2 4 2l1 5q0 4-7 2Z"/>
    <g class="mochi-accessory" data-slot="diya">
      <path d="M20 11h24q-3 9-12 9t-12-9Z" fill="#963a3b" stroke="#ffd17d" stroke-width="1.5"/>
      <path d="M32 1q-6 6-3 9 3 3 6-1 1-3-3-8Z" fill="#fff2a7"/>
    </g>
    <g class="mochi-accessory" data-slot="party_hat">
      <path d="m33 10 12-9 8 18q-11 1-20-9Z" fill="#a43b66" stroke="#ffe29b" stroke-width="1.5"/>
      <path d="m38 7 11 5m-6-8 4 2" stroke="#ffe29b" stroke-width="2"/>
    </g>
    <g class="mochi-accessory" data-slot="scarf">
      <path d="M12 42q19 8 42-2l-2 8q-20 9-37 0Z" fill="#9e3a50" stroke="#e97677" stroke-width="1.1"/>
      <path d="M43 46v12l4 3 6-4-4-12Z" fill="#b95365" stroke="#e97677" stroke-width="1.1"/>
    </g>
    <g class="mochi-accessory" data-slot="sunglasses" stroke="#33213a" stroke-width="2" fill="#382b46">
      <path d="M30 29q3-3 6 0" fill="none"/><rect x="16" y="25" width="15" height="10" rx="4"/>
      <rect x="35" y="25" width="15" height="10" rx="4"/><path d="m20 28 4-1m15 1 4-1" stroke="#dcb1c9" stroke-width="1"/>
    </g>
    </g><text class="mochi-z" x="50" y="15">z</text>
    <g class="mochi-precipitation" data-slot="rain" stroke="#c4e5ff" stroke-width="2" stroke-linecap="round">
      <path d="m9 15-3 6m0 13-3 6m57-20-3 6m4 14-3 6"/>
    </g>
    <g class="mochi-precipitation" data-slot="snow" fill="#f6f7ff">
      <circle cx="7" cy="20" r="2"/><circle cx="5" cy="36" r="1.7"/><circle cx="57" cy="16" r="1.9"/><circle cx="60" cy="35" r="2"/>
    </g>
    <g class="mochi-sparkles"><path d="m8 10 1.3 3.5L13 15l-3.7 1.3L8 20l-1.3-3.7L3 15l3.7-1.5Z"/>
    <path d="m55 7 1 3 3 1-3 1-1 3-1-3-3-1 3-1Z"/><path d="m57 44 .8 2.2L60 47l-2.2.8L57 50l-.8-2.2L54 47l2.2-.8Z"/></g>
    <g class="mochi-desk">
      <path d="M13 51h5v11h-5zm33 0h5v11h-5z" fill="#8a522d"/>
      <rect x="7" y="48" width="50" height="6" rx="2" fill="#bf7943"/>
      <path d="M23 48l3-6h16l3 6z" fill="#ffe3ac"/><path d="M28 45h11" stroke="#ba9366" stroke-width=".9"/>
      <path class="mochi-desk-pencil" d="M34 45l8-13" stroke="#a05c26" stroke-width="2.4" stroke-linecap="round"/>
    </g></svg>`;
  return orb;
}
