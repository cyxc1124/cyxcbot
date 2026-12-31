import { createRoutesFromElements, Navigate, Route } from 'react-router-dom'
import { UnsavedChangesGuard } from './components/UnsavedChanges'
import { Layout } from './components/Layout'
import { SidebarProvider } from './contexts/SidebarContext'
import { LoginPage } from './pages/Login'
import { SetupPage } from './pages/Setup'
import { AdminGuard, AuthGuard, PublicGuard, SetupGuard } from './routes/Guards'
import * as pages from './routes/lazyPages'

export const appRoutes = createRoutesFromElements(
  <>
    <Route element={<SetupGuard />}>
      <Route path="/setup" element={<SetupPage />} />
    </Route>

    <Route element={<PublicGuard />}>
      <Route path="/login" element={<LoginPage />} />
    </Route>

    <Route element={<AuthGuard />}>
      <Route element={<UnsavedChangesGuard />}>
        <Route element={<SidebarProvider><Layout /></SidebarProvider>}>
          <Route index element={<pages.DashboardPage />} />
          <Route element={<AdminGuard />}>
            <Route element={<pages.PushQueryScope />}>
              <Route path="push" element={<Navigate to="/push/queue" replace />} />
              <Route path="push/queue" element={<pages.PushQueuePage />} />
              <Route path="push/records" element={<pages.PushRecordsPage />} />
              <Route path="push/settings" element={<pages.PushSettingsPage />} />
            </Route>
          </Route>
          <Route path="bilibili/dynamic" element={<pages.DynamicMonitorPage />} />
          <Route path="bilibili/live" element={<pages.LiveMonitorPage />} />
          <Route path="x/subscriptions" element={<pages.XMonitorPage />} />
          <Route path="bilibili/parser" element={<pages.LinkParserPage platform="bilibili" />} />
          <Route path="x/parser" element={<pages.LinkParserPage platform="x" />} />
          <Route path="douyin/parser" element={<pages.LinkParserPage platform="douyin" />} />
          <Route path="bilibili/templates" element={<pages.MessageTemplatesPage key="bilibili" platform="bilibili" />} />
          <Route path="x/templates" element={<pages.MessageTemplatesPage key="x" platform="x" />} />
          <Route path="douyin/templates" element={<pages.MessageTemplatesPage key="douyin" platform="douyin" />} />
          <Route path="rust/remote/:tab" element={<pages.RustRconPage area="remote" />} />
          <Route path="rust/players/:tab" element={<pages.RustRconPage area="players" />} />
          <Route path="groups" element={<pages.GroupsPage />} />
          <Route path="friends" element={<pages.PrivatePage />} />
          <Route element={<pages.SettingsLayout />}>
            <Route path="bilibili/settings" element={<pages.SettingsBilibiliMonitorPage />} />
            <Route path="x/settings" element={<pages.SettingsXMonitorPage />} />
            <Route path="bilibili/account" element={<pages.SettingsAccountPage />} />
            <Route path="douyin/account" element={<pages.SettingsDouyinAccountPage />} />
            <Route path="x/account" element={<pages.SettingsXAccountPage />} />
            <Route path="ai-image/sources" element={<pages.SettingsAiImageSourcesPage />} />
            <Route path="ai-image/vision" element={<pages.SettingsAiImageVisionPage />} />
            <Route path="ai-image/command" element={<pages.SettingsAiImageCommandPage />} />
            <Route path="ai-image/cache" element={<pages.SettingsAiImageCachePage />} />
            <Route path="system/connections" element={<pages.SettingsOfficialQQPage />} />
            <Route path="system/permissions" element={<pages.SettingsBotPage />} />
            <Route path="system/commands" element={<pages.SettingsCommandsPage />} />
            <Route path="system/proxies" element={<pages.SettingsProxiesPage />} />
            <Route path="system/advanced" element={<pages.SettingsAdvancedPage />} />
          </Route>
          <Route path="logs" element={<pages.LogsPage />} />
          <Route path="about" element={<pages.AboutPage />} />
        </Route>
      </Route>
    </Route>

    <Route path="*" element={<Navigate to="/" replace />} />
  </>,
)
