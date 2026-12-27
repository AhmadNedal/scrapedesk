'use strict';

const ZILLOW_ROWS = 200;  // the server sends this many rows at a time

const zillowLabel = (text, control) => h('label', { class: 'labeled' }, h('span', { text }), control);

function showZillowLink() {
  document.querySelector('[data-nav="zillow"]').hidden = !meta.zillow_enabled;
}

// The switch, in General settings and in Zillow settings. `changed` runs after it was saved.
function zillowSetting(changed) {
  const status = h('p', { role: 'status', class: 'hint' });
  const link = h('a', { class: 'btn', href: '#/zillow', text: 'Open Zillow' });
  const toggle = h('input', { type: 'checkbox', checked: Boolean(meta.zillow_enabled) });
  const show = () => {
    link.hidden = !toggle.checked;
    status.textContent = toggle.checked ? 'On. Zillow is in the menu under Data.' : 'Off. ScrapeDesk does not contact Zillow.';
  };
  toggle.onchange = async () => {
    toggle.disabled = true;
    try {
      const saved = await api('/zillow/settings', { method: 'PUT', body: { enabled: toggle.checked } });
      meta.zillow_enabled = saved.enabled;
      showZillowLink();
    } catch (error) {
      toast(error.message, 'error');
    }
    toggle.checked = Boolean(meta.zillow_enabled);
    toggle.disabled = false;
    show();
    changed?.();
  };
  show();
  return h('section', { class: 'sheet step-body' }, h('h2', { text: 'Zillow' }),
    h('label', { class: 'check' }, toggle, 'Turn on the Zillow section'), status,
    h('p', { class: 'hint', text: 'US housing prices and rents by state, from the files Zillow Research publishes. It does not collect individual listings.' }),
    h('div', { class: 'actions' }, link, changed ? null : h('a', { class: 'btn', href: '#/zillow/settings', text: 'Zillow settings' })));
}

function zillowOff() {
  view.replaceChildren(h('h1', { text: 'Zillow' }),
    emptyState('The Zillow section is off. Turn it on in Zillow settings.', 'Open Zillow settings', '#/zillow/settings'));
}

function zillowTabs(current) {
  return h('p', { class: 'actions' }, [['data', 'Saved data', '#/zillow'], ['search', 'Search', '#/zillow/search'],
    ['settings', 'Settings', '#/zillow/settings']].map(([key, text, href]) =>
    h('a', { class: 'btn', href, text, 'aria-current': key === current ? 'page' : null })));
}

// Tick boxes for the states. `none` says what it means when nothing is ticked.
function statePicker(names, selected, none) {
  const summary = h('summary', {});
  const boxes = Object.entries(names).map(([code, name]) => {
    const box = h('input', { type: 'checkbox', value: code, checked: selected.includes(code), onchange: count });
    return { box, row: h('label', { class: 'check' }, box, `${name} (${code})`) };
  });
  const chosen = () => boxes.filter(({ box }) => box.checked).map(({ box }) => box.value);
  function count() {
    summary.textContent = `States: ${chosen().join(', ') || none}`;
  }
  const clear = h('button', { type: 'button', class: 'btn', text: 'Clear states', onclick() {
    boxes.forEach(({ box }) => { box.checked = false; });
    count();
  } });
  count();
  return { chosen, node: h('details', { open: true }, summary, h('div', { class: 'grid zillow-states' }, boxes.map(({ row }) => row)), clear) };
}

/* ---------------------------------------------------------------- saved data */

async function zillowDataPage(id) {
  const [settings, options] = await Promise.all([api('/zillow/settings'), api('/zillow/options')]);
  if (id !== pageId) return;
  if (!settings.enabled) return zillowOff();
  const optionList = entries => entries.map(([value, text]) => h('option', { value, text }));
  const metric = h('select', {}, optionList(options.metrics.filter(m => settings.metrics.includes(m.key)).map(m => [m.key, m.label])));
  const state = h('select', {});
  const month = h('select', {});
  const sort = h('select', {}, optionList(Object.entries(options.sorts)));
  const text = h('input', { type: 'search', maxlength: 100, placeholder: 'Miami' });
  const line = h('p', { role: 'status' });
  const problem = h('p', { class: 'notice bad', hidden: true });
  const result = h('section', { class: 'zillow-result' });
  const update = h('button', { type: 'button', class: 'btn primary', text: 'Update now' });
  let offset = 0, seen = null, latest = 0;

  const query = () => ({ metric: metric.value, state: state.value, month: month.value, text: text.value.trim(), sort: sort.value });
  function refill(select, first, values) {
    const before = select.value;
    select.replaceChildren(...optionList([['', first], ...values]));
    select.value = values.some(([value]) => value === before) ? before : '';
  }
  async function load() {
    const turn = ++latest;  // a slow answer to an earlier choice must not replace a newer one
    const data = await api('/zillow/data?' + new URLSearchParams({ ...query(), offset }));
    if (id !== pageId || turn !== latest) return;
    refill(state, 'All chosen places', data.states.map(code => [code, `${options.states[code]} (${code})`]));
    refill(month, 'Newest', data.months.map(value => [value, value]));
    const format = h('select', { 'aria-label': 'Download format', value: deskPreference('format') },
      ['csv', 'xlsx', 'json', 'jsonl', 'xml', 'sqlite'].map(value => h('option', { value, text: value.toUpperCase() })));
    const download = h('button', { type: 'button', class: 'btn', text: 'Download all rows', onclick() {
      location.href = '/api/zillow/data/export?' + new URLSearchParams({ ...query(), format: format.value });
    } });
    const step = (label, by, possible) => h('button', { type: 'button', class: 'btn', text: label, disabled: !possible,
      onclick() { offset += by; reload(); } });
    const last = offset + data.rows.length;
    if (!data.total) {
      const filtered = state.value || month.value || text.value.trim();
      result.replaceChildren(emptyState(filtered ? 'No saved row matches these filters.' : 'Nothing saved yet. Rows appear here after the first update.'));
      return;
    }
    result.replaceChildren(
      h('p', { text: `Rows ${number(offset + 1)}–${number(last)} of ${number(data.total)} · value in ${data.unit}` }),
      h('div', { class: 'actions' }, format, download,
        step('Previous', -ZILLOW_ROWS, offset > 0), step('Next', ZILLOW_ROWS, last < data.total)),
      dataTable(data.columns, data.rows.map(row => ({ ...row, updated_at: when(row.updated_at) })), []));
  }
  const reload = () => load().catch(error => toast(error.message, 'error'));
  const restart = () => { offset = 0; reload(); };
  [metric, state, month, sort].forEach(control => { control.onchange = restart; });
  text.onchange = restart;

  function show(status) {
    const next = !settings.auto ? 'automatic updates are off' : status.next_at ? `next update ${when(status.next_at)}` : 'next update soon';
    line.textContent = status.running ? 'Updating from Zillow…'
      : `${status.updated_at ? `Last updated ${when(status.updated_at)}` : 'Not updated yet'} · ${next}`;
    problem.hidden = status.running || !['failed', 'partial'].includes(status.status);
    problem.textContent = status.message;
    update.disabled = status.running;
  }
  async function watch() {
    let delay = 15000;
    try {
      const status = await api('/zillow/status');
      if (id !== pageId) return;
      show(status);
      if (status.running) delay = 1500;
      if (seen !== status.updated_at) {
        seen = status.updated_at;
        await load();
      }
    } catch (error) {
      if (id !== pageId) return;
      line.textContent = error.message;
    }
    refreshLater(id, delay, watch);
  }
  update.onclick = async () => {
    try {
      show(await api('/zillow/update', { method: 'POST' }));
      refreshLater(id, 1000, soon);
    } catch (error) { toast(error.message, 'error'); }
  };
  // After Update now: look often until it is finished. The slow loop above keeps going on its own.
  async function soon() {
    const status = await api('/zillow/status');
    if (id !== pageId) return;
    show(status);
    if (status.running) return refreshLater(id, 1500, soon);
    seen = status.updated_at;
    await load();
  }

  view.replaceChildren(h('h1', { text: 'Zillow' }), zillowTabs('data'),
    h('section', { class: 'sheet step-body' }, line, problem, h('div', { class: 'actions' }, update)),
    h('section', { class: 'sheet step-body' }, h('div', { class: 'grid' }, zillowLabel('What to show', metric),
      zillowLabel('State', state), zillowLabel('Month', month), zillowLabel('Name contains', text), zillowLabel('Order', sort))),
    result,
    h('p', { class: 'hint' }, 'Monthly figures for cities, not individual listings. Source: ',
      h('a', { href: options.source, target: '_blank', rel: 'noopener noreferrer', text: 'Zillow Research' }), '.'));
  await load();
  seen = (await api('/zillow/status')).updated_at;
  await watch();
}

/* ---------------------------------------------------------------- settings */

async function zillowSettingsPage(id) {
  const [settings, options] = await Promise.all([api('/zillow/settings'), api('/zillow/options')]);
  if (id !== pageId) return;
  const whole = settings.every_hours % 24 === 0;
  const auto = h('input', { type: 'checkbox', checked: settings.auto });
  const every = h('input', { type: 'number', min: 1, max: 8760, required: true, value: whole ? settings.every_hours / 24 : settings.every_hours });
  const unit = h('select', { value: whole ? '24' : '1' }, h('option', { value: '1', text: 'hours' }), h('option', { value: '24', text: 'days' }));
  const keep = h('input', { type: 'number', min: 0, max: 3650, required: true, value: settings.keep_days });
  const metrics = options.metrics.filter(m => m.levels.includes('City')).map(m => {
    const box = h('input', { type: 'checkbox', value: m.key, checked: settings.metrics.includes(m.key) });
    return { box, row: h('label', { class: 'check' }, box, m.label) };
  });
  const chosenMetrics = () => metrics.filter(({ box }) => box.checked).map(({ box }) => box.value);
  const states = statePicker(options.states, settings.states, 'none');
  let cities = settings.cities;

  const cityList = h('ul', { class: 'zillow-cities' });
  function showCities() {
    cityList.replaceChildren(...cities.map(city => h('li', {}, `${city.name}, ${city.state} `,
      h('button', { type: 'button', class: 'btn', text: 'Remove', 'aria-label': `Remove ${city.name}, ${city.state}`, onclick() {
        cities = cities.filter(other => other.id !== city.id);
        showCities();
      } }))));
    if (!cities.length) cityList.replaceChildren(h('li', { class: 'hint', text: 'No single cities chosen.' }));
  }
  showCities();
  const cityName = h('input', { type: 'search', maxlength: 100, placeholder: 'Miami' });
  const matches = h('div', { class: 'actions', role: 'status' });
  const find = h('button', { type: 'button', class: 'btn', text: 'Find city', onclick() {
    const text = cityName.value.trim();
    if (text.length < 2) { matches.textContent = 'Type at least two letters.'; return; }
    if (!chosenMetrics().length) { matches.textContent = 'Choose what to collect first.'; return; }
    const params = new URLSearchParams({ text });
    chosenMetrics().forEach(key => params.append('metrics', key));
    matches.textContent = 'The first search can take a minute while Zillow’s list downloads.';
    busy(find, 'Searching…', async () => {
      let found;
      try { found = await api('/zillow/cities?' + params); } catch (error) { matches.textContent = ''; throw error; }
      if (!found.length) { matches.textContent = 'No city found.'; return; }
      matches.replaceChildren(...found.map(city => h('button', { type: 'button', class: 'btn',
        text: `+ ${city.name}, ${city.state}${city.county ? ` (${city.county})` : ''}`, onclick(event) {
          if (!cities.some(other => other.id === city.id)) cities = [...cities, { id: city.id, name: city.name, state: city.state }];
          showCities();
          event.target.remove();
        } })));
    });
  } });
  cityName.onkeydown = event => { if (event.key === 'Enter') { event.preventDefault(); find.click(); } };

  const save = h('button', { type: 'submit', class: 'btn primary', text: 'Save settings' });
  const saved = h('p', { role: 'status', class: 'hint' });
  const form = h('form', { class: 'step-body', onsubmit(event) {
    event.preventDefault();
    saved.textContent = '';
    busy(save, 'Saving…', async () => {
      if (!chosenMetrics().length) throw new Error('Choose at least one kind of data.');
      const result = await api('/zillow/settings', { method: 'PUT', body: { auto: auto.checked,
        every_hours: Number(every.value) * Number(unit.value), keep_days: Number(keep.value),
        metrics: chosenMetrics(), states: states.chosen(), cities } });
      saved.textContent = !result.enabled ? 'Saved. Updates start when you turn on the Zillow section.'
        : result.auto ? 'Saved. The next update follows the new settings.' : 'Saved. Use Update now on the Zillow page.';
    });
  } },
  h('section', { class: 'sheet step-body' }, h('h2', { text: 'Updates' }),
    h('label', { class: 'check' }, auto, 'Update automatically'),
    h('div', { class: 'grid' }, zillowLabel('Update every', every), zillowLabel('Unit', unit)),
    h('p', { class: 'hint', text: 'ScrapeDesk must be open. A missed update runs after the next start. Zillow publishes new figures once a month, so every few days is enough.' })),
  h('section', { class: 'sheet step-body' }, h('h2', { text: 'Delete old data' }),
    h('div', { class: 'grid' }, zillowLabel('Delete after (days)', keep)),
    h('p', { class: 'hint', text: 'Counted from the last time a row was updated. 0 keeps everything.' })),
  h('section', { class: 'sheet step-body' }, h('h2', { text: 'What to collect' }), metrics.map(({ row }) => row)),
  h('section', { class: 'sheet step-body' }, h('h2', { text: 'Places' }),
    h('p', { class: 'hint', text: 'Collects every city in the ticked states, plus the single cities below. Leave both empty for the whole country.' }),
    h('h3', { text: 'Cities' }), cityList, zillowLabel('City name', cityName), h('div', { class: 'actions' }, find), matches,
    states.node),
  h('div', { class: 'actions' }, save), saved);
  view.replaceChildren(h('h1', { text: 'Zillow settings' }), zillowSetting(() => {}), form);
}

/* ---------------------------------------------------------------- search */

async function zillowPage(id) {
  const current = await api('/zillow/settings');
  if (id !== pageId) return;
  if (!current.enabled) {
    zillowOff();
    return;
  }
  const options = await api('/zillow/options');
  if (id !== pageId) return;
  const metric = h('select', {}, options.metrics.map(m => h('option', { value: m.key, text: m.label })));
  const level = h('select', {});
  const sort = h('select', {}, Object.entries(options.sorts).map(([value, text]) => h('option', { value, text })));
  const text = h('input', { type: 'search', maxlength: 100, placeholder: 'Miami' });
  const states = statePicker(options.states, [], 'all');
  function fillLevels() {
    const before = level.value || 'City';
    const offered = options.metrics.find(m => m.key === metric.value).levels;
    level.replaceChildren(...offered.map(key => h('option', { value: key, text: options.levels[key] })));
    level.value = offered.includes(before) ? before : offered[0];
  }
  metric.onchange = fillLevels;
  fillLevels();

  const result = h('section', { 'aria-live': 'polite', class: 'zillow-result' });
  const submit = h('button', { type: 'submit', class: 'btn primary', text: 'Get data' });
  function showResult(data, query) {
    const format = h('select', { 'aria-label': 'Download format', value: deskPreference('format') },
      ['csv', 'xlsx', 'json', 'jsonl', 'xml', 'sqlite'].map(value => h('option', { value, text: value.toUpperCase() })));
    const download = h('button', { type: 'button', class: 'btn', text: 'Download all rows', onclick() {
      const params = new URLSearchParams({ metric: query.metric, level: query.level, text: query.text, sort: query.sort, format: format.value });
      query.states.forEach(code => params.append('states', code));
      location.href = '/api/zillow/export?' + params;
    } });
    const shown = data.rows.length < data.total ? `, first ${number(data.rows.length)} shown` : '';
    result.replaceChildren(...[
      data.note && h('p', { class: 'notice bad', text: data.note }),
      h('p', { text: `${number(data.total)} places${shown} · value in ${data.unit} · data up to ${data.month}` }),
      data.total ? h('div', { class: 'actions' }, format, download) : null,
      data.total ? dataTable(data.columns, data.rows, []) : emptyState('No place matches. Choose other states or clear the name filter.'),
    ].filter(Boolean));
  }
  const form = h('form', { class: 'sheet step-body', onsubmit(event) {
    event.preventDefault();
    const query = { metric: metric.value, level: level.value, states: states.chosen(), text: text.value.trim(), sort: sort.value };
    busy(submit, 'Loading from Zillow…', async () => {
      const data = await api('/zillow/search', { method: 'POST', body: query });
      if (id !== pageId) return;
      states.node.open = false;  // brings the rows into view
      showResult(data, query);
    });
  } },
  h('div', { class: 'grid' }, zillowLabel('What to show', metric), zillowLabel('By', level), zillowLabel('Name contains', text), zillowLabel('Order', sort)),
  states.node,
  h('div', { class: 'actions' }, submit));
  view.replaceChildren(h('h1', { text: 'Search Zillow data' }), zillowTabs('search'),
    h('p', { text: 'Typical prices, rents and homes for sale in the United States. These are monthly figures for places, not individual listings.' }),
    form, result,
    h('p', { class: 'hint' }, 'Source: ', h('a', { href: options.source, target: '_blank', rel: 'noopener noreferrer', text: 'Zillow Research' }),
      '. Credit Zillow and check its terms before you publish the figures.'));
}
