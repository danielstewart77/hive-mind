// The access pages' DOM checks (feature 2.52, story 1128): the real
// rendered pages and the real console helper at the fetch boundary, the
// pattern provider-form.cjs set. Run by tests/test_access_pages.py, or by
// hand:
//
//   node access-section.cjs <mind-detail.html> <access-page.html> <console.js>
//
// What the console itself answers is stood in for here; what is asserted is
// what the pages do with the answers: the mind's Access section listing
// each access with where it comes from, its controls sending the decision
// the buttons name, the groups page listing members, accesses and roles and
// its first-role warning naming each mind before the save.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const { JSDOM, VirtualConsole } = require('jsdom');

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

const reply = (body, status = 200) => ({
  ok: status === 200, status, json: async () => body,
});

function makeDom(pagePath, url, helperPath, stubs) {
  const calls = [];
  const confirms = [];
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', error => errors.push(error));
  const dom = new JSDOM(fs.readFileSync(pagePath, 'utf8'), {
    url, runScripts: 'dangerously', virtualConsole,
    beforeParse(window) {
      window.fetch = async (url, init = {}) => {
        const body = init.body ? JSON.parse(init.body) : undefined;
        calls.push({url, method: (init.method || 'GET').toUpperCase(), body});
        for (const [pattern, answer] of stubs) {
          if (pattern.test(url)) {
            return typeof answer === 'function' ? answer(url, body) : answer;
          }
        }
        return reply({});
      };
      window.confirm = message => { confirms.push(String(message)); return true; };
      window.prompt = (message, current) => { confirms.push(String(message)); return current; };
      window.eval(fs.readFileSync(helperPath, 'utf8'));
    },
  });
  return {dom, calls, confirms, errors};
}

const MIND = {
  id: 'id-reader', name: 'reader', owner: 'daniel',
  gateway_url: 'http://reader.local:8420', harness: 'dsh', model: 'm',
};

const MIND_STUBS = [
  [/\/rename$/, reply({status: 'none'})],
  [/^\/api\/settings\/minds$/, reply({minds: [MIND]})],
  [/\/configuration$/, reply({detail: 'not answering'}, 502)],
  [/^\/api\/roles$/, reply({roles: [
    {id: 1, slug: 'general', name: 'General', general: true, skills: []},
    {id: 7, slug: 'board-planner', name: 'Board Planner', skills: []},
  ]})],
  [/\/roles$/, reply({
    grants: {managed: false, skills: [], hooks: [], tools: []},
    roles: [],
    group_roles: [{id: 7, slug: 'board-planner', name: 'Board Planner',
                   groups: [{id: 5, name: 'Code minds'}]}],
    suggested_tiers: [],
  })],
  [/\/access$/, reply({
    mind_id: 'id-reader', mind: 'reader', owner: 'daniel', managed: false,
    groups: [{id: 5, name: 'Code minds'}],
    accesses: [{access: 'read-the-board', has: true, given: false,
                taken_away: false, decision: null,
                groups: [{id: 5, name: 'Code minds'}]}],
  })],
];

const GROUPS_STUBS = [
  [/^\/api\/access\/groups$/, reply({
    groups: [{
      id: 5, name: 'Code minds', created_at: 1.0,
      members: [{mind_id: 'id-reader', name: 'reader', managed: false}],
      accesses: ['read-the-board'],
      roles: [{id: 7, slug: 'board-planner', name: 'Board Planner'}],
    }],
    accesses: ['read-the-board'],
  })],
  [/^\/api\/roles$/, reply({roles: [
    {id: 1, slug: 'general', name: 'General'},
    {id: 7, slug: 'board-planner', name: 'Board Planner'},
    {id: 8, slug: 'operator', name: 'Operator'},
  ]})],
];

(async () => {
  const [mindPage, accessPage, helper] = process.argv.slice(2);

  // ── the mind's page: the Access section beside the Roles section ──────
  const mind = makeDom(mindPage, 'https://testserver/minds/id-reader', helper, MIND_STUBS);
  await delay(150);
  const doc = mind.dom.window.document;
  const access = doc.getElementById('mind-access');
  assert.equal(access.hidden, false, 'the Access section is hidden');
  const accessText = access.textContent;
  assert.match(accessText, /read-the-board/);
  assert.match(accessText, /has it/);
  assert.match(accessText, /through the group Code minds/);
  assert.match(accessText, /does not put it under role management/);
  const buttons = Array.from(access.querySelectorAll('button[data-access-action]'))
    .map(button => button.dataset.accessAction);
  assert.deepEqual(buttons.sort(), ['give', 'take']);
  // A role that comes through a group is listed beside the ticked ones,
  // named with its group, and not tickable.
  const through = doc.getElementById('mind-roles-through');
  assert.match(through.textContent, /Board Planner/);
  assert.match(through.textContent, /Code minds/);
  assert.equal(through.querySelectorAll('input').length, 0,
               'a group role must be listed, not tickable');

  // The take-away control sends the taken-away decision for this access.
  const take = access.querySelector('button[data-access-action="take"]');
  take.dispatchEvent(new mind.dom.window.Event('click', {bubbles: true}));
  await delay(50);
  const taken = mind.calls.find(call =>
    call.method === 'PUT' && call.url === '/api/minds/id-reader/access/read-the-board');
  assert.ok(taken, 'the take-away button sent no decision');
  assert.equal(taken.body.decision, 'taken-away');

  // The owner may take their own mind out of the group it belongs to.
  const leave = doc.querySelector('#mind-access-groups button[data-leave-group]');
  assert.ok(leave, 'the groups the mind belongs to are not listed');
  leave.dispatchEvent(new mind.dom.window.Event('click', {bubbles: true}));
  await delay(50);
  assert.ok(mind.calls.some(call =>
    call.method === 'DELETE' && call.url === '/api/access/groups/5/members/id-reader'),
    'the leave-group button sent nothing');
  assert.deepEqual(mind.errors, []);
  mind.dom.window.close();

  // ── the groups page: members, accesses, roles, and the first-role yes ─
  const groups = makeDom(accessPage, 'https://testserver/access', helper, GROUPS_STUBS);
  await delay(150);
  const gdoc = groups.dom.window.document;
  const table = gdoc.getElementById('groups-table').textContent;
  assert.match(table, /Code minds/);
  assert.match(table, /reader/);
  assert.match(table, /read-the-board/);
  assert.match(table, /Board Planner/);
  const roleOptions = Array.from(
    gdoc.querySelectorAll('#groups-table form[data-form="give-role"] select[name="role"] option'))
    .map(option => option.value);
  assert.deepEqual(roleOptions, ['7'], 'general and operator are never given to a group');

  // Taking the role away from the group.
  const takeRole = gdoc.querySelector('button[data-action="take-role"]');
  assert.ok(takeRole, 'the group role has no take-away control');
  takeRole.dispatchEvent(new groups.dom.window.Event('click', {bubbles: true}));
  await delay(50);
  assert.ok(groups.calls.some(call =>
    call.method === 'DELETE' && call.url === '/api/access/groups/5/roles/7'),
    'the take-role button sent nothing');

  // Giving the group a role names each mind not under role management
  // before the save, and waits for the yes.
  const giveForm = gdoc.querySelector('#groups-table form[data-form="give-role"]');
  giveForm.dispatchEvent(new groups.dom.window.Event('submit', {bubbles: true, cancelable: true}));
  await delay(50);
  const posted = groups.calls.find(call =>
    call.method === 'POST' && call.url === '/api/access/groups/5/roles');
  assert.ok(posted, 'giving the group a role sent nothing');
  assert.equal(posted.body.role_id, 7);
  assert.ok(groups.confirms.some(message =>
    message.includes('reader') && message.includes('not under role management')
    && message.includes('narrowed to the skills')),
    'the first-role warning did not name the mind: ' + JSON.stringify(groups.confirms));

  // A new group is made with the name typed.
  gdoc.getElementById('group-new-name').value = 'Lens reviewers';
  gdoc.getElementById('group-new-form')
    .dispatchEvent(new groups.dom.window.Event('submit', {bubbles: true, cancelable: true}));
  await delay(50);
  assert.ok(groups.calls.some(call =>
    call.method === 'POST' && call.url === '/api/access/groups'
    && call.body.name === 'Lens reviewers'), 'the new group form sent nothing');
  assert.deepEqual(groups.errors, []);
  groups.dom.window.close();

  console.log('Access section, group roles beside the direct ones, the first-role '
    + 'warning, and the groups page controls passed.');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});