import { lazy } from 'react'
import { Timer } from 'lucide-react'

import type { ModuleDefinition } from '../types'

export const isochronesModule: ModuleDefinition = {
  id: 'isochrones',
  title: 'Isochrones',
  description: 'Travel-time areas around one or more origins, by departure time, direction and traffic.',
  icon: Timer,
  path: '/isochrones',
  nav: { section: 'Review', order: 30 },
  fullBleed: true,
  component: lazy(() => import('./IsochronesPage')),
  endpoints: ['POST /api/isochrones'],
}
