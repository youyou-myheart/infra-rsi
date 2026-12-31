document.querySelectorAll('[data-add-form]').forEach(button => {
  button.addEventListener('click', () => {
    const prefix = button.dataset.addForm;
    const total = document.getElementById('id_' + prefix + '-TOTAL_FORMS');
    if (+total.value >= 50) return;
    const template = document.getElementById(prefix + '-empty');
    const container = document.getElementById(prefix + '-forms');
    container.insertAdjacentHTML('beforeend', template.innerHTML.replaceAll('__prefix__', total.value));
    total.value = +total.value + 1;
    container.lastElementChild.querySelector('input:not([type=hidden])')?.focus();
  });
});

const map = document.getElementById('workflow-map');
if (map) {
  function draw() {
    const rows = [...document.querySelectorAll('#nodes-forms .config-form-row')].map(row => {
      const value = key => row.querySelector(`[name$="-${key}"]`)?.value || '';
      return {name: value('name'), success: value('success'), failure: value('failure'), deleted: row.querySelector('[name$="-DELETE"]')?.checked};
    }).filter(row => row.name && !row.deleted);
    const names = [...new Set(rows.map(row => row.name)), 'done', 'failed'];
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', `0 0 640 ${Math.max(110, names.length * 78)}`);
    svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', '流程节点连接图');
    svg.style.width = '100%'; svg.style.maxWidth = '720px';
    const add = (type, attributes, content) => {const el = document.createElementNS(ns, type); for(const [k,v] of Object.entries(attributes)) el.setAttribute(k,v); if(content) el.textContent = content; svg.append(el); return el;};
    const invalid = [];
    for (const [i, row] of rows.entries()) {
      for (const branch of ['success', 'failure']) {
        const j = names.indexOf(row[branch]);
        if(j < 0) { invalid.push(`${row.name} → ${row[branch] || '未填写'}`); continue; }
        const x = branch === 'success' ? 340 : 410;
        const y1 = i * 78 + 30, y2 = j * 78 + 30;
        add('path', {d:`M 270 ${y1} C ${x} ${y1}, ${x} ${y2}, 278 ${y2}`, fill:'none', stroke:branch === 'success' ? '#187563' : '#b86935', 'stroke-width':2, 'stroke-dasharray':branch === 'success' ? '0' : '5 4'});
        add('path', {d:`M 283 ${y2-4} L 275 ${y2} L 283 ${y2+4}`, fill:'none', stroke:branch === 'success' ? '#187563' : '#b86935'});
      }
    }
    names.forEach((name,i) => {add('rect', {x:10,y:i*78+8,width:260,height:44,rx:8,fill:'#f2f5f3',stroke:'#b9cec5'});add('text',{x:24,y:i*78+35,fill:'#203a32','font-size':16}, name);});
    map.replaceChildren(svg);
    document.getElementById('workflow-check').textContent = invalid.length ? '请修正分支：' + invalid.join('；') : '分支目标完整。发布时继续检查可达性、执行者权限与脚本格式。';
  }
  document.querySelector('.config-form')?.addEventListener('input', draw);
  document.querySelectorAll('[data-add-form]').forEach(button => button.addEventListener('click', draw));
  draw();
}

const mode = document.getElementById('id_mode');
if (mode) {
  function showTemplateFields() {
    const scripted = mode.value === 'script';
    const topFields = mode.closest('.config-fields');
    topFields.querySelectorAll('[data-config-field]').forEach(field => {
      const name = field.dataset.configField;
      if (name === 'script' || name.startsWith('script_')) field.hidden = !scripted;
      if (name === 'start') field.hidden = scripted;
    });
    document.getElementById('nodes-forms').closest('.config-section').hidden = scripted;
  }
  mode.addEventListener('change', showTemplateFields);
  showTemplateFields();
  document.getElementById('pipeline-example')?.addEventListener('click', () => {
    const script = document.getElementById('id_script');
    if (script.value && !confirm('替换当前脚本为示例？')) return;
    mode.value = 'script';
    script.value = `#!/usr/bin/env bash
set -euo pipefail
mkdir -p reports
# ci 脚本需由项目提供；参数也可从 RSI_TASK_FILE 读取。
suite=$(python3 -c 'import json,os; print(json.loads(os.environ["RSI_INPUTS_JSON"]).get("suite", "smoke"))')
cleanup() {
  rc=$?
  trap - EXIT
  cleanup_rc=0
  ./ci/cleanup.sh || cleanup_rc=$?
  if [[ "$rc" -eq 0 ]]; then rc=$cleanup_rc; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' TERM INT
echo '[部署] 启动服务'
./ci/deploy.sh
echo '[就绪] 检查服务'
./ci/wait-ready.sh
echo '[测试] 运行 case'
./ci/run-cases.sh "$suite" 2>&1 | tee reports/cases.log
echo '[完成] case 已通过'
`;
    document.getElementById('id_script_artifacts').value = 'reports/cases.log';
    showTemplateFields();
    script.focus();
  });
}
