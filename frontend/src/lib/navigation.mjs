// 侧栏按任务分组。项目问答与知识库问答仍是两个独立入口。
export function navigationFor(permissions=[]) {
  const has=permission=>permissions.includes(permission)
  const maintainer=permissions.some(p=>['knowledge.create','knowledge.manage','system.manage'].includes(p))
  const canManageOrg=permissions.some(p=>['system.manage','organization.manage','members.manage','roles.manage'].includes(p))
  const groups=[
    {id:'ask',title:'提问',items:[
      {id:'ask',title:'问答',symbol:'⌕'}
    ]},
    {id:'content',title:'内容',items:[
      ...(maintainer?[{id:'documents',title:'知识资料',symbol:'▤'},{id:'jobs',title:'处理任务',symbol:'◷'}]:[]),
      ...(has('system.manage')?[{id:'backends',title:'知识底座',symbol:'⇄'}]:[])
    ]},
    {id:'project-setup',title:'项目',items:has('system.manage')?[
      {id:'project-admin',title:'项目管理',symbol:'⚙'},
      {id:'code-projects',title:'代码项目',symbol:'▣'}
    ]:[]},
    {id:'governance',title:'治理',items:[
      ...(canManageOrg?[{id:'directory',title:'企业与权限',symbol:'♙'}]:[]),
      ...(has('traces.view')?[{id:'traces',title:'问答审计',symbol:'◎'}]:[]),
      ...(has('system.manage')?[{id:'audit',title:'操作记录',symbol:'≡'}]:[]),
      ...(has('logs.view')?[{id:'logs',title:'运行日志',symbol:'≋'}]:[])
    ]}
  ]
  return groups.filter(group=>group.items.length)
}

export function navigationPages(groups){
  return groups.flatMap(group=>group.items)
}
