// Maritime Radar watchdog. Runs on Google's servers every 10 minutes (free), with the Mac off.
// GitHub's own timer does not fire on this repo, so the repo keeps time with chain.yml (it restarts itself).
// This script makes sure that never stops: if the chain is dead it restarts it, and if that fails
// it starts the alerts run itself. The GitHub key lives in Script Properties (GH_TOKEN), never in this file.
// Source: tools/google_timer in the maritime-radar repo. Upload with: clasp push
var API = 'https://api.github.com/repos/aperetrutov-hue/maritime-radar/actions/workflows/';
var STALE_MIN = 14;

function gh_(method, path, body) {
  var opt = {
    method: method,
    muteHttpExceptions: true,
    headers: {
      Authorization: 'Bearer ' + PropertiesService.getScriptProperties().getProperty('GH_TOKEN'),
      Accept: 'application/vnd.github+json'
    }
  };
  if (body) { opt.contentType = 'application/json'; opt.payload = JSON.stringify(body); }
  return UrlFetchApp.fetch(API + path, opt);
}

// Minutes since this workflow last started (a very big number if it never did).
function age_(workflow) {
  var r = gh_('get', workflow + '/runs?per_page=1');
  if (r.getResponseCode() !== 200) throw new Error('GitHub answered ' + r.getResponseCode() + ' for ' + workflow);
  var runs = JSON.parse(r.getContentText()).workflow_runs || [];
  return runs.length ? (Date.now() - new Date(runs[0].created_at).getTime()) / 60000 : 1e9;
}

function start_(workflow) {
  var code = gh_('post', workflow + '/dispatches', { ref: 'main' }).getResponseCode();
  console.log('start ' + workflow + ' -> ' + code);
  return code === 204;
}

function tick() {
  var chain = age_('chain.yml'), alerts = age_('alerts.yml');
  if (chain <= STALE_MIN && alerts <= STALE_MIN) return;          // all is well
  if (chain > STALE_MIN && start_('chain.yml')) return;           // the new chain link starts the alerts run
  if (!start_('alerts.yml')) throw new Error('could not start the alerts run');   // Google emails the owner
}

// Run once by hand in the editor: (re)creates the 10-minute timer.
function install() {
  ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(10).create();
  if (typeof SECRET_ !== 'undefined') PropertiesService.getScriptProperties().setProperty('GH_TOKEN', SECRET_);
  tick();
}
