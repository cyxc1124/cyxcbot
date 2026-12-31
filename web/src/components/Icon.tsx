import {
  ArrowPathIcon,
  ArrowUpRightIcon,
  AtSymbolIcon,
  Bars3Icon,
  BoltIcon,
  ChartBarIcon,
  CheckIcon,
  ChevronDoubleLeftIcon,
  ChevronDoubleRightIcon,
  ChevronRightIcon,
  CircleStackIcon,
  ClockIcon,
  CloudIcon,
  Cog6ToothIcon,
  CommandLineIcon,
  ComputerDesktopIcon,
  CpuChipIcon,
  CubeIcon,
  DocumentTextIcon,
  ExclamationTriangleIcon,
  FolderIcon,
  GlobeAltIcon,
  HomeIcon,
  InformationCircleIcon,
  KeyIcon,
  LinkIcon,
  ListBulletIcon,
  MagnifyingGlassIcon,
  PaintBrushIcon,
  PaperAirplaneIcon,
  PencilSquareIcon,
  PhotoIcon,
  PlayCircleIcon,
  PlusIcon,
  RssIcon,
  ServerIcon,
  ShieldCheckIcon,
  SignalIcon,
  SparklesIcon,
  Squares2X2Icon,
  TrashIcon,
  TvIcon,
  UsersIcon,
  VideoCameraIcon,
  ViewColumnsIcon,
  ChatBubbleLeftRightIcon,
  XMarkIcon,
} from '@heroicons/react/24/outline'

const consoleIcons = {
  home: HomeIcon,
  play: PlayCircleIcon,
  video: VideoCameraIcon,
  messages: ChatBubbleLeftRightIcon,
  send: PaperAirplaneIcon,
  users: UsersIcon,
  settings: Cog6ToothIcon,
  document: DocumentTextIcon,
  info: InformationCircleIcon,
  photo: PhotoIcon,
  paint: PaintBrushIcon,
  desktop: ComputerDesktopIcon,
  cloud: CloudIcon,
  globe: GlobeAltIcon,
  server: ServerIcon,
  command: CommandLineIcon,
  grid: Squares2X2Icon,
  cube: CubeIcon,
  x: XMarkIcon,
  'at-symbol': AtSymbolIcon,
  refresh: ArrowPathIcon,
  'arrow-up-right': ArrowUpRightIcon,
  menu: Bars3Icon,
  'collapse-left': ChevronDoubleLeftIcon,
  'collapse-right': ChevronDoubleRightIcon,
  'chevron-right': ChevronRightIcon,
  rss: RssIcon,
  signal: SignalIcon,
  cpu: CpuChipIcon,
  database: CircleStackIcon,
  columns: ViewColumnsIcon,
  list: ListBulletIcon,
  chart: ChartBarIcon,
  search: MagnifyingGlassIcon,
  plus: PlusIcon,
  edit: PencilSquareIcon,
  trash: TrashIcon,
  check: CheckIcon,
  warning: ExclamationTriangleIcon,
  shield: ShieldCheckIcon,
  key: KeyIcon,
  link: LinkIcon,
  clock: ClockIcon,
  folder: FolderIcon,
  sparkles: SparklesIcon,
  tv: TvIcon,
  bolt: BoltIcon,
}

export type IconName =
  | keyof typeof consoleIcons
  | 'sun'
  | 'moon'
  | 'user'
  | 'lock-closed'
  | 'eye'
  | 'eye-slash'
  | 'arrow-right'
  | 'chevron-down'

export function Icon({ name, className = 'size-4' }: { name: IconName; className?: string }) {
  if (name in consoleIcons) {
    const Component = consoleIcons[name as keyof typeof consoleIcons]
    return <Component className={className} aria-hidden="true" />
  }
  return (
    <svg viewBox="0 0 24 24" className={className} aria-hidden="true" focusable="false">
      <use href={`/ui-icons.svg#${name}`} />
    </svg>
  )
}
