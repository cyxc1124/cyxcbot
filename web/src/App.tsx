import { lazy } from 'react'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { Layout } from './components/Layout'
import { ToastContainer } from './components/ToastContainer'
import { AuthProvider } from './contexts/AuthContext'
import { SidebarProvider } from './contexts/SidebarContext'
import { ToastProvider } from './contexts/ToastContext'
import { LoginPage } from './pages/Login'
import { SetupPage } from './pages/Setup'
import { AdminGuard, AuthGuard, PublicGuard, SetupGuard } from './routes/Guards'

const AboutPage = lazy(() => import('./pages/About').then((module) => ({ default: module.AboutPage })))
const DashboardPage = lazy(() => import('./pages/Dashboard').then((module) => ({ default: module.DashboardPage })))
const DynamicMonitorPage = lazy(() => import('./pages/DynamicMonitor').then((module) => ({ default: module.DynamicMonitorPage })))
const LogsPage = lazy(() => import('./pages/Logs').then((module) => ({ default: module.LogsPage })))
const GroupsPage = lazy(() => import('./pages/Groups').then((module) => ({ default: module.GroupsPage })))
const PrivatePage = lazy(() => import('./pages/Private').then((module) => ({ default: module.PrivatePage })))
const LiveMonitorPage = lazy(() => import('./pages/LiveMonitor').then((module) => ({ default: module.LiveMonitorPage })))
const MessageTemplatesPage = lazy(() => import('./pages/MessageTemplates').then((module) => ({ default: module.MessageTemplatesPage })))
const SettingsBilibiliMonitorPage = lazy(() => import('./pages/settings/SettingsMonitor').then((module) => ({ default: module.SettingsBilibiliMonitorPage })))
const SettingsXMonitorPage = lazy(() => import('./pages/settings/SettingsMonitor').then((module) => ({ default: module.SettingsXMonitorPage })))
const SettingsLayout = lazy(() => import('./pages/settings/SettingsLayout').then((module) => ({ default: module.SettingsLayout })))
const SettingsAccountPage = lazy(() => import('./pages/settings/SettingsAccount').then((module) => ({ default: module.SettingsAccountPage })))
const SettingsBotPage = lazy(() => import('./pages/settings/SettingsBot').then((module) => ({ default: module.SettingsBotPage })))
const SettingsAdvancedPage = lazy(() => import('./pages/settings/SettingsAdvanced').then((module) => ({ default: module.SettingsAdvancedPage })))
const SettingsAiImageCachePage = lazy(() => import('./pages/settings/SettingsAiImageCache').then((module) => ({ default: module.SettingsAiImageCachePage })))
const SettingsAiImageCommandPage = lazy(() => import('./pages/settings/SettingsAiImageCommand').then((module) => ({ default: module.SettingsAiImageCommandPage })))
const SettingsAiImageSourcesPage = lazy(() => import('./pages/settings/SettingsAiImageSources').then((module) => ({ default: module.SettingsAiImageSourcesPage })))
const SettingsAiImageVisionPage = lazy(() => import('./pages/settings/SettingsAiImageVision').then((module) => ({ default: module.SettingsAiImageVisionPage })))
const SettingsCommandsPage = lazy(() => import('./pages/settings/SettingsCommands').then((module) => ({ default: module.SettingsCommandsPage })))
const SettingsDouyinAccountPage = lazy(() => import('./pages/settings/SettingsDouyinAccount').then((module) => ({ default: module.SettingsDouyinAccountPage })))
const SettingsOfficialQQPage = lazy(() => import('./pages/settings/SettingsOfficialQQ').then((module) => ({ default: module.SettingsOfficialQQPage })))
const SettingsProxiesPage = lazy(() => import('./pages/settings/SettingsProxies').then((module) => ({ default: module.SettingsProxiesPage })))
const SettingsXAccountPage = lazy(() => import('./pages/settings/SettingsXAccount').then((module) => ({ default: module.SettingsXAccountPage })))
const XMonitorPage = lazy(() => import('./pages/XMonitor').then((module) => ({ default: module.XMonitorPage })))
const RustRconPage = lazy(() => import('./pages/RustRcon').then((module) => ({ default: module.RustRconPage })))
const LinkParserPage = lazy(() => import('./pages/LinkParser').then((module) => ({ default: module.LinkParserPage })))
const PushQueryScope = lazy(() => import('./pages/push/PushQueryScope').then((module) => ({ default: module.PushQueryScope })))
const PushQueuePage = lazy(() => import('./pages/push/PushQueuePage').then((module) => ({ default: module.PushQueuePage })))
const PushRecordsPage = lazy(() => import('./pages/push/PushRecordsPage').then((module) => ({ default: module.PushRecordsPage })))
const PushSettingsPage = lazy(() => import('./pages/push/PushSettingsPage').then((module) => ({ default: module.PushSettingsPage })))

export default function App() {
  return (
    <AuthProvider>
      <ToastProvider>
        <BrowserRouter>
          <Routes>
            <Route element={<SetupGuard />}>
              <Route path="/setup" element={<SetupPage />} />
            </Route>

            <Route element={<PublicGuard />}>
              <Route path="/login" element={<LoginPage />} />
            </Route>

            <Route element={<AuthGuard />}>
              <Route element={<SidebarProvider><Layout /></SidebarProvider>}>
                <Route index element={<DashboardPage />} />
                <Route element={<AdminGuard />}>
                  <Route element={<PushQueryScope />}>
                    <Route path="push" element={<Navigate to="/push/queue" replace />} />
                    <Route path="push/queue" element={<PushQueuePage />} />
                    <Route path="push/records" element={<PushRecordsPage />} />
                    <Route path="push/settings" element={<PushSettingsPage />} />
                  </Route>
                </Route>
                <Route path="bilibili/dynamic" element={<DynamicMonitorPage />} />
                <Route path="bilibili/live" element={<LiveMonitorPage />} />
                <Route path="x/subscriptions" element={<XMonitorPage />} />
                <Route path="bilibili/parser" element={<LinkParserPage platform="bilibili" />} />
                <Route path="x/parser" element={<LinkParserPage platform="x" />} />
                <Route path="douyin/parser" element={<LinkParserPage platform="douyin" />} />
                <Route path="bilibili/templates" element={<MessageTemplatesPage platform="bilibili" />} />
                <Route path="x/templates" element={<MessageTemplatesPage platform="x" />} />
                <Route path="douyin/templates" element={<MessageTemplatesPage platform="douyin" />} />
                <Route path="rust/remote/:tab" element={<RustRconPage area="remote" />} />
                <Route path="rust/players/:tab" element={<RustRconPage area="players" />} />
                <Route path="groups" element={<GroupsPage />} />
                <Route path="friends" element={<PrivatePage />} />
                <Route element={<SettingsLayout />}>
                  <Route path="bilibili/settings" element={<SettingsBilibiliMonitorPage />} />
                  <Route path="x/settings" element={<SettingsXMonitorPage />} />
                  <Route path="bilibili/account" element={<SettingsAccountPage />} />
                  <Route path="douyin/account" element={<SettingsDouyinAccountPage />} />
                  <Route path="x/account" element={<SettingsXAccountPage />} />
                  <Route path="ai-image/sources" element={<SettingsAiImageSourcesPage />} />
                  <Route path="ai-image/vision" element={<SettingsAiImageVisionPage />} />
                  <Route path="ai-image/command" element={<SettingsAiImageCommandPage />} />
                  <Route path="ai-image/cache" element={<SettingsAiImageCachePage />} />
                  <Route path="system/connections" element={<SettingsOfficialQQPage />} />
                  <Route path="system/permissions" element={<SettingsBotPage />} />
                  <Route path="system/commands" element={<SettingsCommandsPage />} />
                  <Route path="system/proxies" element={<SettingsProxiesPage />} />
                  <Route path="system/advanced" element={<SettingsAdvancedPage />} />
                </Route>
                <Route path="logs" element={<LogsPage />} />
                <Route path="about" element={<AboutPage />} />
              </Route>
            </Route>

            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
          <ToastContainer />
        </BrowserRouter>
      </ToastProvider>
    </AuthProvider>
  )
}
