import MarkdownIt from 'markdown-it'
import { publicSourceUrl } from './project-evidence.js'

const options={html:false,linkify:true,breaks:true}
const markdown=new MarkdownIt(options)
// 项目回答可以直接引用来源文字，图片语法不能触发浏览器对外请求。
const projectMarkdown=new MarkdownIt(options).disable('image')
projectMarkdown.validateLink=url=>Boolean(publicSourceUrl(url))
projectMarkdown.renderer.rules.link_open=(tokens,index,options,env,renderer)=>{
  tokens[index].attrSet('rel','noopener noreferrer')
  return renderer.renderToken(tokens,index,options)
}

export function renderMarkdown(value,project=false){
  return (project?projectMarkdown:markdown).render(value||'')
}
