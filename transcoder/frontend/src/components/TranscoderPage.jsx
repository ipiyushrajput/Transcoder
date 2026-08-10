import React, { useState, useCallback } from 'react'
import {
  Box, AppBar, Toolbar, Typography, Tabs, Tab, Container, Chip,
} from '@mui/material'
import { Routes, Route, Navigate, useNavigate, useLocation } from 'react-router-dom'
import MovieIcon from '@mui/icons-material/Movie'
import LiveTvIcon from '@mui/icons-material/LiveTv'
import ListAltIcon from '@mui/icons-material/ListAlt'
import VODTranscoder from './VOD/VODTranscoder'
import LiveTranscoder from './Live/LiveTranscoder'
import JobsTable from './shared/JobsTable'

const TAB_PATHS = ['/transcoder/vod', '/transcoder/live', '/transcoder/jobs']

function tabFromPath(pathname) {
  if (pathname.endsWith('/vod')) return 0
  if (pathname.endsWith('/live')) return 1
  return 2
}

export default function TranscoderPage() {
  const navigate = useNavigate()
  const location = useLocation()
  // Form seed for clone/edit. Cleared on a manual tab switch so navigating by
  // hand always yields a clean form.
  const [prefill, setPrefill] = useState(null)

  const tab = tabFromPath(location.pathname)

  // Jobs -> VOD/Live with the job's config loaded (clone = new job, edit =
  // update that same job in place).
  const handleOpenInForm = useCallback((jobType, formData) => {
    setPrefill({ type: jobType, data: formData })
    navigate(jobType === 'VOD' ? TAB_PATHS[0] : TAB_PATHS[1])
  }, [navigate])

  const handleTabChange = (_, v) => {
    setPrefill(null)
    navigate(TAB_PATHS[v])
  }

  // location.key changes on every navigation, so keying the routed component
  // on it remounts that page each time it is navigated to. Every page fetches
  // its data on mount, so Live/VOD/Jobs always render the currently persisted
  // state rather than whatever was cached before the user navigated away.
  const navKey = location.key || location.pathname

  return (
    <Box sx={{ minHeight: '100vh', bgcolor: 'background.default' }}>
      <AppBar position="static" elevation={0} sx={{ bgcolor: 'background.paper', borderBottom: '1px solid rgba(255,255,255,0.1)' }}>
        <Toolbar>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mr: 4 }}>
            <Box
              component="img"
              src="https://images.samsung.com/is/image/samsung/assets/in/tvs/smart-tv/samsung-tv-plus/samsung-tv-plus-icon.jpg"
              alt="Samsung TV Plus"
              sx={{ width: 36, height: 36, borderRadius: 2, objectFit: 'cover', flexShrink: 0 }}
            />
            <Typography variant="h6" sx={{ fontWeight: 700, letterSpacing: '-0.5px' }}>
              Transcoder
            </Typography>
            <Chip label="Inhouse" size="small" color="secondary" sx={{ height: 20, fontSize: 10 }} />
          </Box>
          <Tabs
            value={tab}
            onChange={handleTabChange}
            sx={{
              '& .MuiTab-root': { minWidth: 120, fontWeight: 600, fontSize: 14 },
              '& .MuiTabs-indicator': { bgcolor: 'primary.main', height: 3, borderRadius: '3px 3px 0 0' },
            }}
          >
            <Tab icon={<MovieIcon fontSize="small" />} iconPosition="start" label="VOD" />
            <Tab icon={<LiveTvIcon fontSize="small" />} iconPosition="start" label="Live" />
            <Tab icon={<ListAltIcon fontSize="small" />} iconPosition="start" label="Jobs" />
          </Tabs>
        </Toolbar>
      </AppBar>

      <Container maxWidth="xl" sx={{ py: 3 }}>
        <Routes>
          <Route
            path="vod"
            element={
              <VODTranscoder
                key={navKey}
                onNavigateToJobs={() => navigate(TAB_PATHS[2])}
                prefillData={prefill?.type === 'VOD' ? prefill.data : null}
              />
            }
          />
          <Route
            path="live"
            element={
              <LiveTranscoder
                key={navKey}
                onNavigateToJobs={() => navigate(TAB_PATHS[2])}
                prefillData={prefill?.type === 'LIVE' ? prefill.data : null}
              />
            }
          />
          <Route
            path="jobs"
            element={<JobsTable key={navKey} onOpenInForm={handleOpenInForm} />}
          />
          <Route path="*" element={<Navigate to={TAB_PATHS[2]} replace />} />
        </Routes>
      </Container>
    </Box>
  )
}
