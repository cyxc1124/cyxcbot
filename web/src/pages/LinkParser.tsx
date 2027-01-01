import { useListScroll } from '../hooks/useListState'
import { Link, useSearchParams } from 'react-router-dom'
import { LinkParserGroupPolicyTab, LinkParserUserPolicyTab } from '../components/LinkParserPolicyTabs'
import { DouyinLinkParserGroupPolicyTab, DouyinLinkParserUserPolicyTab } from '../components/DouyinLinkParserPolicyTabs'
import { XLinkParserGroupPolicyTab, XLinkParserUserPolicyTab } from '../components/XLinkParserPolicyTabs'
import { SubPageTabs } from '../components/SubPageTabs'
import { templateCategoryLabels, type TemplateCategory } from '../constants/messageTemplates'

const policies = {
  bilibili: { groups: LinkParserGroupPolicyTab, friends: LinkParserUserPolicyTab },
  x: { groups: XLinkParserGroupPolicyTab, friends: XLinkParserUserPolicyTab },
  douyin: { groups: DouyinLinkParserGroupPolicyTab, friends: DouyinLinkParserUserPolicyTab },
}

export function LinkParserPage({ platform }: { platform: TemplateCategory }) {
  const [searchParams, setSearchParams] = useSearchParams()
  const scope = searchParams.get('scope') === 'friends' ? 'friends' : 'groups'
  useListScroll(`parser:${platform}:${scope}`)
  const Policy = policies[platform][scope]

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="page-title">{templateCategoryLabels[platform]}链接解析</h2>
          <p className="page-subtitle">
            按群组或好友管理解析策略，与会话页使用同一份配置。消息响应权限不影响主动订阅推送。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs">
          <Link to={`/${platform}/account`} className="link-inline">
            {platform === 'x' ? '账号与代理' : '账号'}
          </Link>
          <Link to={`/${platform}/templates`} className="link-inline">
            消息模板
          </Link>
          <Link to={scope === 'groups' ? '/groups' : '/friends'} className="link-inline">
            {scope === 'groups' ? '群消息权限' : '好友消息权限'}
          </Link>
          <Link to="/system/advanced" className="link-inline">
            共享媒体目录
          </Link>
        </div>
      </div>

      <SubPageTabs
        tabs={{ groups: '群组', friends: '好友' }}
        value={scope}
        onChange={(value) => {
          setSearchParams((current) => {
            current.set('scope', value)
            return current
          })
        }}
      />

      <div className="card">
        <Policy />
      </div>
    </div>
  )
}
