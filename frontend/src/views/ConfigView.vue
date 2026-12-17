<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { useAuthStore } from '../stores/auth'
import type { PlatformLinkStatus } from '../stores/sensors'

const deviceProfile = ref<object | null>(null)
const bufferStatus = ref({ unsynced_count: 0, synced_count: 0, cloud_available: true })
const loading = ref(false)
const systemConfig = ref({
  influxdb_retention_days: 30,
  digital_twin_enabled: false,
  digital_twin_host: '',
  digital_twin_port: 443,
  digital_twin_topic: '',
  digital_twin_username: '',
  digital_twin_password: '',
  digital_twin_entity_type: 'AgriSensor',
  gateway_name: ''
})
const sarefTypes = [
  'AgriculturalRobot',
  'AgriSensor',
  'AgriParcel',
  'AgriOperation',
  'AgriculturalTractor',
  'AgriculturalImplement',
  'WeatherObserved',
  'SatelliteImageObservation',
  'VegetationIndex',
  'LivestockAnimal',
  'LivestockGroup',
  'LivestockFarm',
  'LivestockProduction',
  'PhotovoltaicInstallation',
  'EnergyStorageSystem',
]
const savingSystem = ref(false)

const entityTypeSelect = ref('AgriSensor')

function handleTypeChange() {
  if (entityTypeSelect.value !== 'Custom') {
    systemConfig.value.digital_twin_entity_type = entityTypeSelect.value
  } else {
    // If switching to custom, keep current value if it's not in the list, or clear if it is
    if (sarefTypes.includes(systemConfig.value.digital_twin_entity_type)) {
      systemConfig.value.digital_twin_entity_type = ''
    }
  }
}

// --- Platform link ---------------------------------------------------------
const authStore = useAuthStore()
const linkStatus = ref<PlatformLinkStatus | null>(null)
const linkUnreachable = ref(false)
const pairUrl = ref('')
const pairCode = ref('') // typed once; cleared after every attempt; never stored or logged
const pairing = ref(false)
const pairError = ref<string | null>(null)
const unpairing = ref(false)
let linkTimer: ReturnType<typeof setInterval> | null = null
const LINK_REFRESH_MS = 15000

const INSTALL_ID_ALARM = 'install_id_invalid'

const PAIR_ERROR_TEXT: Record<string, string> = {
  pairing_failed: 'The platform did not accept the pairing code. Check the code and try again; each code works once.',
  mqtt_username_mismatch: 'The platform and this logger disagree on the messaging account. Ask the platform administrator for a new code.',
  unreachable: 'Cannot reach the platform. Check the address and the network.',
  install_id_invalid: 'The identity of this installation cannot be read. Pairing is disabled until it is repaired.',
  storage_failed: 'This logger could not save the pairing. Check the disk space and the permissions of its data folder, then try again.',
}

const ALARM_TEXT: Record<string, string> = {
  install_id_invalid: 'The identity of this installation cannot be read. Pairing is disabled until it is repaired.',
  link_unreadable: 'The stored link with the platform cannot be read.',
  applied_document_lost: 'The stored routing was lost; outputs configured only on the platform have stopped until the platform sends it again.',
}

const REJECTION_TEXT: Record<string, string> = {
  omits_published: 'The platform routing leaves out outputs that are already published.',
  malformed: 'The platform routing document is not valid.',
  duplicate_output: 'The platform routing lists the same output twice.',
  unknown_id: 'The platform routing names outputs this logger does not have.',
  bad_external_id: 'The platform routing uses a device name that is not allowed.',
  cutover_mismatch: 'The first platform routing differs from what gateway.yaml publishes today, so it was not applied.',
}

const PROBLEM_TEXT: Record<string, string> = {
  omitted: 'left out',
  duplicate: 'listed twice',
  unmatched: 'not matched to a platform device',
  unknown: 'not known to this logger',
  bad_external_id: 'device name not allowed',
  topic: 'topic differs from gateway.yaml',
  key: 'key differs from gateway.yaml',
  statistics: 'statistics differ from gateway.yaml',
  window: 'window differs from gateway.yaml',
  hash_mismatch: 'content does not match its fingerprint',
  apikey_unusable: 'the stored platform key cannot form a topic',
  storage_failed: 'could not be saved on this logger; it will be tried again',
  window_out_of_range: 'window must be between 60 and 86400 seconds',
  unknown_statistic: 'unknown statistic name',
  duplicate_key: 'two outputs publish the same key',
}

// Under a "not valid" rejection the same words name a malformed field, not a difference.
const MALFORMED_PROBLEM_TEXT: Record<string, string> = {
  'document is not an object': 'the document is not an object',
  schema: 'unexpected schema',
  version: 'version is missing or not valid',
  devices: 'devices are missing or not valid',
  removed: 'removed list is not valid',
  externalId: 'device name is missing or not valid',
  windowSeconds: 'window is not a whole number',
  outputs: 'outputs are missing or not valid',
  sensorUid: 'sensor id is missing or not valid',
  outputUid: 'output id is missing or not valid',
  key: 'key is missing or not valid',
  statistics: 'statistics are not valid',
}

const DECLARATION_ERROR_TEXT: Record<string, string> = {
  too_large: 'The sensor declaration is too large to send.',
  too_many_sensors: 'This logger has more sensors than the platform accepts.',
  too_many_outputs: 'A sensor has more outputs than the platform accepts.',
  invalid: 'The platform rejected the declaration.',
  hash_disagreement: 'The platform computed a different fingerprint for the declaration; it will be sent again.',
}

const LAST_ERROR_TEXT: Record<string, string> = {
  unreachable: 'Cannot reach the platform.',
  unauthorized: 'The platform did not accept the credential of this logger.',
  unexpected_response: 'The platform sent an unexpected answer.',
  internal_error: 'Internal error while contacting the platform.',
  declaration_unavailable: 'The sensor declaration is not available.',
  storage_failed: 'This logger could not save a file; it will try again.',
  no_credential: 'This logger has no credential for the platform.',
}

// Known values get a fixed sentence; anything else is shown as plain text.
function known(map: Record<string, string>, value: string | null | undefined): string {
  if (!value) return ''
  return map[value] ?? value
}

// The MQTT state comes with the status; typed here so the shared store type stays as it is.
type LinkStatusWithMqtt = PlatformLinkStatus & {
  mqtt?: { connected: boolean }
  queue?: {
    queued: number
    oldest_at: string | null
    undeliverable: number
    dropped: number
    growing: boolean
    disk_error: boolean
    unheard?: number
    unheard_since?: string | null
    refused?: number
  }
}

function problemText(reason: string, problem: string | undefined): string {
  if (reason === 'malformed' && problem && MALFORMED_PROBLEM_TEXT[problem]) {
    return MALFORMED_PROBLEM_TEXT[problem]
  }
  return known(PROBLEM_TEXT, problem)
}

const isAdmin = computed(() => authStore.isAdmin)
const installIdAlarm = computed(() => linkStatus.value?.routing.alarm === INSTALL_ID_ALARM)
const canPair = computed(
  () => !pairing.value && !installIdAlarm.value && pairUrl.value.trim() !== '' && pairCode.value !== ''
)

const mqttText = computed(() => {
  const m = (linkStatus.value as LinkStatusWithMqtt | null)?.mqtt
  if (!m) return ''
  return m.connected ? 'Connected' : 'Not connected, trying again'
})

// Data not yet confirmed by the platform's broker. While it drains, the values the
// platform shows as current are as late as the oldest message here.
const queueText = computed(() => {
  const q = (linkStatus.value as LinkStatusWithMqtt | null)?.queue
  if (!q) return ''
  if (!q.queued) return 'Nothing waiting'
  return `${q.queued} messages; oldest ${formatTime(q.oldest_at)}. The platform shows late values until they are sent.`
})

const queueProblems = computed(() => {
  const q = (linkStatus.value as LinkStatusWithMqtt | null)?.queue
  if (!q) return []
  const problems: string[] = []
  if (q.unheard) problems.push(`The platform's broker accepts the data of ${q.unheard} Devices but nobody receives it there, since ${formatTime(q.unheard_since)}. It is kept here and sent later.`)
  if (q.refused) problems.push(`The platform does not allow the data of ${q.refused} Devices: they may have been removed or moved there. It is kept here until the queue limit.`)
  if (q.growing) problems.push('More data is produced than can be sent: the queue keeps growing. Raise outbox_rate in gateway.yaml.')
  if (q.undeliverable) problems.push(`Messages the platform never accepted, set aside: ${q.undeliverable}.`)
  if (q.dropped) problems.push(`Messages lost because the queue was full or too old: ${q.dropped}.`)
  if (q.disk_error) problems.push('The queue cannot be written to disk: a restart would lose it.')
  return problems
})

const modeText = computed(() =>
  linkStatus.value?.routing.mode === 'platform'
    ? 'configured from the platform'
    : 'publishing from gateway.yaml'
)

const declarationText = computed(() => {
  const d = linkStatus.value?.declaration
  if (!d) return ''
  if (d.error === 'hash_disagreement') return 'Not confirmed by the platform'
  if (d.error) return 'Rejected'
  if (d.accepted) return 'Accepted by the platform'
  if (d.hash) return 'Sent, waiting for the platform'
  return 'Not sent yet'
})

function formatTime(value: string | null | undefined): string {
  if (!value) return 'never'
  const d = new Date(value)
  return isNaN(d.getTime()) ? value : d.toLocaleString()
}

async function fetchLinkStatus() {
  try {
    const response = await api.get<PlatformLinkStatus>('/api/platform-link')
    linkStatus.value = response.data
    linkUnreachable.value = false
  } catch {
    linkUnreachable.value = true
  }
}

async function pairWithPlatform() {
  if (!canPair.value) return
  pairing.value = true
  pairError.value = null
  const payload = { platform_url: pairUrl.value.trim(), code: pairCode.value }
  pairCode.value = ''
  try {
    const response = await api.post<PlatformLinkStatus>('/api/platform-link/pair', payload)
    linkStatus.value = response.data
    linkUnreachable.value = false
    pairUrl.value = ''
  } catch (e: any) {
    const detail = e?.response?.data?.detail
    if (typeof detail === 'string') {
      pairError.value = PAIR_ERROR_TEXT[detail] ?? detail
    } else if (e?.response) {
      pairError.value = 'Pairing failed.'
    } else {
      pairError.value = PAIR_ERROR_TEXT.unreachable
    }
  } finally {
    payload.code = ''
    pairCode.value = ''
    pairing.value = false
  }
}

async function unpairFromPlatform() {
  if (!confirm('Unpair this logger from the platform?\n\nAfter unpairing, this logger publishes only what its gateway.yaml configures.')) return
  unpairing.value = true
  try {
    await api.delete('/api/platform-link')
    await fetchLinkStatus()
  } catch (e: any) {
    alert('Unpair failed: ' + (typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : e.message))
  } finally {
    unpairing.value = false
  }
}

onMounted(() => {
  fetchLinkStatus()
  linkTimer = setInterval(fetchLinkStatus, LINK_REFRESH_MS)
})

onUnmounted(() => {
  if (linkTimer !== null) clearInterval(linkTimer)
  linkTimer = null
})

onMounted(async () => {
  await Promise.all([
    fetchDeviceProfile(),
    fetchBufferStatus(),
    fetchSystemConfig(),
  ])
})

async function fetchSystemConfig() {
  try {
    const response = await api.get('/api/config/system')
    systemConfig.value = response.data
    
    // Init dropdown
    if (systemConfig.value.digital_twin_entity_type) {
        if (sarefTypes.includes(systemConfig.value.digital_twin_entity_type)) {
            entityTypeSelect.value = systemConfig.value.digital_twin_entity_type
        } else {
            entityTypeSelect.value = 'Custom'
        }
    }
  } catch (e) {
    console.error('Failed to fetch system config:', e)
  }
}

async function saveSystemConfig() {
  savingSystem.value = true
  try {
    await api.put('/api/config/system', systemConfig.value)
    alert('System configuration saved successfully')
  } catch (e: any) {
    alert('Failed to save configuration: ' + (e.response?.data?.detail || e.message))
  } finally {
    savingSystem.value = false
  }
}

async function fetchDeviceProfile() {
  try {
    const response = await api.get('/api/config/device-profile')
    deviceProfile.value = response.data
  } catch (e) {
    console.error('Failed to fetch device profile:', e)
  }
}

async function fetchBufferStatus() {
  try {
    const response = await api.get('/api/config/buffer/status')
    bufferStatus.value = response.data
  } catch (e) {
    console.error('Failed to fetch buffer status:', e)
  }
}

async function flushBuffer() {
  loading.value = true
  try {
    const response = await api.post('/api/config/buffer/flush')
    alert(`Flushed ${response.data.synced} readings`)
    await fetchBufferStatus()
  } catch (e) {
    alert('Flush failed')
  } finally {
    loading.value = false
  }
}

async function downloadProfile() {
  try {
    const response = await api.get('/api/config/device-profile/download')
    // Correctly handle Blob response if configured, or if the API returns JSON, we wrap it.
    // However, the API returns JSONResponse which axios parses. 
    // We can just stringify the already fetched profile or fetching the download endpoint.
    // Actually the download endpoint returns content-disposition but axios might parse JSON body.
    // Safer to stringify deviceProfile.value directly if we trust it matches.
    // Or request blob.
    
    // Let's rely on stringifying deviceProfile.value which we have.
    // It is up to date since we fetch it on mount.
    
    const blob = new Blob([JSON.stringify(deviceProfile.value, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    // Generate filename
    const date = new Date().toISOString().split('T')[0].replace(/-/g, '')
    const name = systemConfig.value.gateway_name || 'datak-gateway'
    a.download = `device-profile-${name}-${date}.json`
    a.click()
    URL.revokeObjectURL(url)
  } catch (e) {
    alert('Download failed')
  }
}

async function exportConfig() {
  try {
    const response = await api.get('/api/config/export')
    const blob = new Blob([JSON.stringify(response.data, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'gateway-config.json'
    a.click()
    URL.revokeObjectURL(url)
  } catch (e) {
    alert('Export failed')
  }
}
</script>

<template>
  <div>
    <div class="page-header">
      <h1 class="page-title">Configuration</h1>
    </div>

    <div class="config-grid">
      <!-- Platform link -->
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Platform link</h2>
          <button
            v-if="isAdmin && linkStatus?.paired"
            class="btn btn-secondary"
            :disabled="unpairing"
            @click="unpairFromPlatform"
          >
            <i :class="['pi', unpairing ? 'pi-spin pi-spinner' : 'pi-link']"></i>
            Unpair
          </button>
        </div>

        <p v-if="linkUnreachable" style="color: var(--text-muted); margin-bottom: 1rem;">
          Cannot reach the logger backend.<template v-if="linkStatus"> Showing the last known state.</template>
        </p>

        <p v-if="linkStatus?.routing.alarm" style="color: var(--warning); margin-bottom: 1rem;">
          <i class="pi pi-exclamation-triangle"></i>
          {{ known(ALARM_TEXT, linkStatus.routing.alarm) }}
        </p>

        <!-- Paired -->
        <div v-if="linkStatus?.paired" class="form-grid">
          <div class="form-group full-width">
            <label>Platform address</label>
            <div>{{ linkStatus.platform_url }}</div>
          </div>
          <div class="form-group">
            <label>Last contact</label>
            <div>{{ formatTime(linkStatus.last_poll_at) }}</div>
            <small v-if="linkStatus.last_error" class="help-text">
              {{ known(LAST_ERROR_TEXT, linkStatus.last_error) }}
            </small>
          </div>
          <div v-if="mqttText" class="form-group">
            <label>Messaging connection</label>
            <div>{{ mqttText }}</div>
          </div>
          <div v-if="queueText" class="form-group">
            <label>Data waiting to be sent</label>
            <div>{{ queueText }}</div>
            <small v-for="problem in queueProblems" :key="problem" class="help-text">{{ problem }}</small>
          </div>
          <div class="form-group">
            <label>Mode</label>
            <div>{{ modeText }}</div>
          </div>
          <div class="form-group">
            <label>Sensor declaration</label>
            <div>{{ declarationText }}</div>
            <small v-if="linkStatus.declaration.error" class="help-text">
              {{ known(DECLARATION_ERROR_TEXT, linkStatus.declaration.error) }}
            </small>
          </div>
          <div v-if="linkStatus.routing.last_rejection" class="form-group full-width">
            <label>Last routing rejected</label>
            <div>{{ known(REJECTION_TEXT, linkStatus.routing.last_rejection.reason) }}</div>
            <ul v-if="linkStatus.routing.last_rejection.details.length > 0" style="margin: 0.5rem 0 0 1.25rem;">
              <li v-for="(d, i) in linkStatus.routing.last_rejection.details" :key="i">
                <strong v-if="d.name || d.outputUid">{{ d.name || d.outputUid }}</strong>
                <span v-if="d.problem"> ({{ problemText(linkStatus.routing.last_rejection.reason, d.problem) }})</span>
                <small v-if="d.hint === 'set_twin_attribute'" class="help-text">
                  Set the Digital Twin attribute of this output on the logger so the platform can match it.
                </small>
              </li>
            </ul>
          </div>
        </div>

        <!-- Unpaired -->
        <div v-else-if="linkStatus" class="form-grid">
          <template v-if="isAdmin">
            <div class="form-group full-width">
              <label>Platform address (https://…)</label>
              <input
                v-model="pairUrl"
                class="form-input"
                type="url"
                placeholder="https://platform.example"
                autocomplete="off"
                :disabled="installIdAlarm || pairing"
              />
            </div>
            <div class="form-group full-width">
              <label>Pairing code</label>
              <input
                v-model="pairCode"
                class="form-input"
                type="password"
                autocomplete="off"
                :disabled="installIdAlarm || pairing"
                @keyup.enter="pairWithPlatform"
              />
              <small class="help-text">One-time code from the platform. It is not stored.</small>
            </div>
            <div class="form-group full-width">
              <button class="btn btn-primary" :disabled="!canPair" @click="pairWithPlatform">
                <i :class="['pi', pairing ? 'pi-spin pi-spinner' : 'pi-link']"></i>
                Pair
              </button>
            </div>
            <p v-if="pairError" class="full-width" style="color: var(--warning);">{{ pairError }}</p>
          </template>
          <p v-else class="full-width" style="color: var(--text-muted);">
            Not paired. An administrator can pair this logger with a platform.
          </p>
        </div>
      </div>

      <!-- System Settings -->
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">System Settings</h2>
          <button 
            class="btn btn-primary" 
            @click="saveSystemConfig" 
            :disabled="savingSystem"
          >
            <i :class="['pi', savingSystem ? 'pi-spin pi-spinner' : 'pi-save']"></i>
            Save Changes
          </button>
        </div>
        
        <div class="form-grid">
          <div class="form-group">
            <label>Gateway Name</label>
            <input v-model="systemConfig.gateway_name" class="form-input" type="text" placeholder="DaTaK Gateway" />
          </div>
          
          <div class="form-group">
             <label>Data Retention (Days)</label>
             <input v-model.number="systemConfig.influxdb_retention_days" class="form-input" type="number" min="1" />
             <small class="help-text">Data older than this will be automatically deleted from InfluxDB.</small>
          </div>

          <div class="form-group" style="grid-column: 1 / -1; margin-top: 1rem; border-top: 1px solid var(--border); padding-top: 1rem;">
             <div class="checkbox-wrapper">
                <input type="checkbox" id="dt-enabled" v-model="systemConfig.digital_twin_enabled">
                <label for="dt-enabled" style="font-weight: 600;">Enable Digital Twin Integration (MQTT)</label>
             </div>
          </div>
          
          <template v-if="systemConfig.digital_twin_enabled">
            <div class="form-group full-width">
              <label>SAREF4Agri Entity Type</label>
              <div style="display: flex; gap: 0.5rem;">
                <select 
                  v-model="entityTypeSelect" 
                  class="form-input" 
                  @change="handleTypeChange"
                >
                  <option v-for="type in sarefTypes" :key="type" :value="type">{{ type }}</option>
                  <option value="Custom">Other / Custom...</option>
                </select>
                <input 
                  v-if="entityTypeSelect === 'Custom'"
                  v-model="systemConfig.digital_twin_entity_type" 
                  type="text" 
                  class="form-input" 
                  placeholder="e.g. MultiSensorStation"
                />
              </div>
              <small class="help-text">Select a standard type or define a custom one for this gateway.</small>
            </div>

            <div class="form-group">
              <label>MQTT Broker Host</label>
              <input v-model="systemConfig.digital_twin_host" class="form-input" type="text" placeholder="mqtt.example.com" />
            </div>
            
            <div class="form-group">
              <label>MQTT Port</label>
              <input v-model.number="systemConfig.digital_twin_port" class="form-input" type="number" placeholder="8883" />
            </div>

            <div class="form-group full-width">
              <label>Topic for Attributes</label>
              <input v-model="systemConfig.digital_twin_topic" class="form-input" type="text" placeholder="/org/device/attrs" />
            </div>
            
            <div class="form-group">
              <label>Username (Optional)</label>
              <input v-model="systemConfig.digital_twin_username" class="form-input" type="text" />
            </div>

            <div class="form-group">
              <label>Password / Token</label>
              <input v-model="systemConfig.digital_twin_password" class="form-input" type="password" />
            </div>
          </template>
        </div>
      </div>

      <!-- Device Profile -->
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Device Profile</h2>
          <button class="btn btn-primary" @click="downloadProfile">
            <i class="pi pi-download"></i>
            Download JSON
          </button>
        </div>
        <p style="color: var(--text-muted); margin-bottom: 1rem;">
          Export the device profile to configure your Digital Twin platform.
        </p>
        <div v-if="deviceProfile" class="code-block">
          <pre>{{ JSON.stringify(deviceProfile, null, 2).slice(0, 500) }}...</pre>
        </div>
      </div>

      <!-- Buffer Status -->
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Store & Forward Buffer</h2>
          <button 
            class="btn btn-secondary" 
            @click="flushBuffer"
            :disabled="loading || bufferStatus.unsynced_count === 0"
          >
            <i :class="['pi', loading ? 'pi-spin pi-spinner' : 'pi-sync']"></i>
            Flush Now
          </button>
        </div>
        
        <div class="buffer-stats">
          <div class="buffer-stat">
            <div class="stat-value">{{ bufferStatus.unsynced_count }}</div>
            <div class="stat-label">Pending Sync</div>
          </div>
          <div class="buffer-stat">
            <div class="stat-value">{{ bufferStatus.synced_count }}</div>
            <div class="stat-label">Synced</div>
          </div>
          <div class="buffer-stat">
            <div :class="['status-badge', bufferStatus.cloud_available ? 'success' : 'warning']">
              {{ bufferStatus.cloud_available ? 'Connected' : 'Buffering' }}
            </div>
            <div class="stat-label">Cloud Status</div>
          </div>
        </div>
      </div>

      <!-- Export/Import -->
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">Configuration Backup</h2>
        </div>
        <p style="color: var(--text-muted); margin-bottom: 1rem;">
          Export your current configuration for backup or migration.
        </p>
        <div style="display: flex; gap: 0.75rem;">
          <button class="btn btn-primary" @click="exportConfig">
            <i class="pi pi-download"></i>
            Export Config
          </button>
          <button class="btn btn-secondary" disabled>
            <i class="pi pi-upload"></i>
            Import Config
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.config-grid {
  display: grid;
  gap: 1.5rem;
}

.code-block {
  background: var(--background);
  border-radius: 8px;
  padding: 1rem;
  overflow-x: auto;
}

.code-block pre {
  font-size: 0.75rem;
  color: var(--text-muted);
  margin: 0;
}

.buffer-stats {
  display: flex;
  gap: 2rem;
}

.buffer-stat {
  text-align: center;
}

.buffer-stat .stat-value {
  font-size: 1.5rem;
  font-weight: 700;
}

.buffer-stat .stat-label {
  font-size: 0.75rem;
  color: var(--text-muted);
}

.status-badge {
  display: inline-block;
  padding: 0.375rem 0.75rem;
  border-radius: 20px;
  font-size: 0.75rem;
  font-weight: 600;
}

.status-badge.success {
  background: rgba(34, 197, 94, 0.15);
  color: var(--success);
}

.status-badge.warning {
  background: rgba(234, 179, 8, 0.15);
  color: var(--warning);
}
</style>
