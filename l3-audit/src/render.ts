import { readFile, writeFile } from 'node:fs/promises';
import { privateIPv4 } from './private-endpoints.js';

export interface OwnerSyncSettings { vaultName: string; secretName: string; tenantId: string; schedule?: string }
export interface DeploymentSettings {
  image: string; clientId: string; storageUrl: string; dce: string; dcr: string; privateEndpointIps: string[];
  zoneRedundant?: boolean;
  // Present when the optional-l3 deployment granted the writer identity the read-only owner sync key.
  ownerSync?: OwnerSyncSettings | null;
}
export function render(settings: DeploymentSettings): object[] {
  for (const [field, pattern] of [
    ['image', /^[a-z0-9]+\.azurecr\.io\/[a-z0-9/._-]+@sha256:[a-f0-9]{64}$/],
    ['clientId', /^[a-f0-9-]{36}$/i],
    ['storageUrl', /^https:\/\/[a-z0-9]{3,24}\.blob\.core\.windows\.net\/?$/],
    ['dce', /^https:\/\/[a-z0-9.-]+\.ingest\.monitor\.azure\.com\/?$/],
    ['dcr', /^dcr-[a-f0-9]{32}$/],
  ] as const) {
    if (typeof settings[field] !== 'string' || !pattern.test(settings[field])) {
      throw new Error(`Invalid L3 deployment field: ${field}; verify the approved image digest and infrastructure outputs`);
    }
  }
  if (!Array.isArray(settings.privateEndpointIps) || !settings.privateEndpointIps.length
    || !settings.privateEndpointIps.every(privateIPv4)) {
    throw new Error('Invalid L3 deployment field: privateEndpointIps; discover actual approved PE NIC private IPv4 addresses, not REPLACE placeholders');
  }
  if (settings.zoneRedundant !== undefined && typeof settings.zoneRedundant !== 'boolean') {
    throw new Error('Invalid L3 deployment field: zoneRedundant; use the optional-l3 deployment output');
  }
  const zoneRedundant = settings.zoneRedundant === true;
  const ownerSync = settings.ownerSync ?? undefined;
  if (ownerSync !== undefined) {
    for (const [field, pattern] of [
      ['vaultName', /^[a-zA-Z][a-zA-Z0-9-]{1,22}[a-zA-Z0-9]$/],
      ['secretName', /^[a-zA-Z0-9-]{1,127}$/],
      ['tenantId', /^[a-f0-9-]{36}$/i],
    ] as const) {
      if (typeof ownerSync[field] !== 'string' || !pattern.test(ownerSync[field])) {
        throw new Error(`Invalid L3 deployment field: ownerSync.${field}; use the optional-l3 deployment output`);
      }
    }
    if (ownerSync.schedule !== undefined && (typeof ownerSync.schedule !== 'string'
      || !/^[0-9*/,-]+( [0-9*/,-]+){4}$/.test(ownerSync.schedule))) {
      throw new Error('Invalid L3 deployment field: ownerSync.schedule; use a five-field cron expression');
    }
  }
  const labels = { 'app.kubernetes.io/name': 'l3-audit' };
  const metadata = (name: string): object => ({ name, namespace: 'litellm', labels });
  const tcp = (port: number): object[] => [{ protocol: 'TCP', port }];
  const policy = (name: string, selector: object, from: object[], port: number): object => ({
    apiVersion: 'networking.k8s.io/v1', kind: 'NetworkPolicy', metadata: metadata(name),
    spec: { podSelector: { matchLabels: selector }, policyTypes: ['Ingress'],
      ingress: [{ from, ports: tcp(port) }] },
  });
  // AKS ships no ZRS disk class; a zonal LRS spool would pin its replica to one zone.
  const spoolClass = { apiVersion: 'storage.k8s.io/v1', kind: 'StorageClass', metadata: { name: 'l3-spool-zrs', labels },
    provisioner: 'disk.csi.azure.com', parameters: { skuName: 'StandardSSD_ZRS' }, reclaimPolicy: 'Delete',
    volumeBindingMode: 'WaitForFirstConsumer', allowVolumeExpansion: true };
  const gateway = { 'app.kubernetes.io/name': 'litellm', 'app.kubernetes.io/component': 'gateway' };
  const egress = (name: string, selector: object): object => ({
    apiVersion: 'networking.k8s.io/v1', kind: 'NetworkPolicy', metadata: metadata(name), spec: {
      podSelector: { matchLabels: selector }, policyTypes: ['Egress'], egress: [
        { to: [{ namespaceSelector: { matchLabels: { 'kubernetes.io/metadata.name': 'kube-system' } },
          podSelector: { matchLabels: { 'k8s-app': 'kube-dns' } } }],
          ports: [{ protocol: 'UDP', port: 53 }, { protocol: 'TCP', port: 53 }] },
        { to: [{ podSelector: { matchLabels: gateway } }], ports: tcp(4000) },
        { to: settings.privateEndpointIps.map(ip => ({ ipBlock: { cidr: `${ip}/32` } })), ports: tcp(443) },
        // Entra token exchange uses approved public authority endpoints via the existing firewall.
        { to: [{ ipBlock: { cidr: '0.0.0.0/0', except: ['10.0.0.0/8', '169.254.169.254/32', '172.16.0.0/12', '192.168.0.0/16'] } }], ports: tcp(443) },
      ],
    } });
  // The sync pods carry their own name so the l3-audit Service, PDB and proxy ingress never select them.
  const syncLabels = { 'app.kubernetes.io/name': 'l3-owner-sync' };
  const ownerSyncDocuments = ownerSync === undefined ? [] : [
    { apiVersion: 'secrets-store.csi.x-k8s.io/v1', kind: 'SecretProviderClass', metadata: metadata('l3-owner-sync'), spec: {
      provider: 'azure', parameters: { usePodIdentity: 'false', clientID: settings.clientId,
        keyvaultName: ownerSync.vaultName, tenantId: ownerSync.tenantId,
        objects: `array:
  - |
    objectName: ${ownerSync.secretName}
    objectAlias: key
    objectType: secret
` } } },
    { apiVersion: 'batch/v1', kind: 'CronJob', metadata: metadata('l3-owner-sync'), spec: {
      schedule: ownerSync.schedule ?? '17 * * * *', concurrencyPolicy: 'Forbid', startingDeadlineSeconds: 900,
      successfulJobsHistoryLimit: 3, failedJobsHistoryLimit: 3,
      jobTemplate: { spec: { backoffLimit: 2, activeDeadlineSeconds: 900, ttlSecondsAfterFinished: 86400,
        template: { metadata: { labels: { ...syncLabels, 'azure.workload.identity/use': 'true' } }, spec: {
          serviceAccountName: 'l3-audit', automountServiceAccountToken: false, restartPolicy: 'Never',
          nodeSelector: { workload: 'litellm' },
          securityContext: { runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001,
            seccompProfile: { type: 'RuntimeDefault' } },
          containers: [{ name: 'l3-owner-sync', image: settings.image, command: ['node', 'dist/src/owners.js'],
            env: [{ name: 'L3_DCE_URL', value: settings.dce }, { name: 'L3_DCR_ID', value: settings.dcr },
              { name: 'L3_OWNER_KEY_FILE', value: '/mnt/owner-sync/key' }],
            resources: { requests: { cpu: '50m', memory: '128Mi' }, limits: { cpu: '500m', memory: '256Mi' } },
            securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: { drop: ['ALL'] } },
            volumeMounts: [{ name: 'owner-sync', mountPath: '/mnt/owner-sync', readOnly: true }] }],
          volumes: [{ name: 'owner-sync', csi: { driver: 'secrets-store.csi.k8s.io', readOnly: true,
            volumeAttributes: { secretProviderClass: 'l3-owner-sync' } } }],
        } } } },
    } },
    policy('l3-owner-sync-backend-ingress', gateway, [{ podSelector: { matchLabels: syncLabels } }], 4000),
    egress('l3-owner-sync-egress', syncLabels),
  ];
  return [
    ...(zoneRedundant ? [spoolClass] : []),
    { apiVersion: 'v1', kind: 'ServiceAccount', metadata: {
      ...metadata('l3-audit'), annotations: { 'azure.workload.identity/client-id': settings.clientId } } },
    { apiVersion: 'v1', kind: 'Service', metadata: metadata('l3-audit'), spec: {
      selector: labels, ports: [{ name: 'http', port: 8080, targetPort: 8080 }], type: 'ClusterIP' } },
    { apiVersion: 'apps/v1', kind: 'StatefulSet', metadata: metadata('l3-audit'), spec: {
      serviceName: 'l3-audit', replicas: 2, selector: { matchLabels: labels },
      updateStrategy: { type: 'RollingUpdate' },
      template: { metadata: { labels: { ...labels, 'azure.workload.identity/use': 'true' } }, spec: {
        serviceAccountName: 'l3-audit', automountServiceAccountToken: false, terminationGracePeriodSeconds: 60,
        nodeSelector: { workload: 'litellm' },
        securityContext: { runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, fsGroup: 10001,
          seccompProfile: { type: 'RuntimeDefault' } },
        topologySpreadConstraints: [{ maxSkew: 1, topologyKey: 'kubernetes.io/hostname',
          whenUnsatisfiable: 'ScheduleAnyway', labelSelector: { matchLabels: labels } },
        ...(zoneRedundant ? [{ maxSkew: 1, topologyKey: 'topology.kubernetes.io/zone',
          whenUnsatisfiable: 'ScheduleAnyway', labelSelector: { matchLabels: labels } }] : [])],
        containers: [{ name: 'l3-audit', image: settings.image,
          ports: [{ containerPort: 8080, name: 'http' }],
          env: [{ name: 'L3_STORAGE_URL', value: settings.storageUrl }, { name: 'L3_DCE_URL', value: settings.dce },
            { name: 'L3_DCR_ID', value: settings.dcr }, { name: 'L3_SPOOL', value: '/spool' }],
          resources: { requests: { cpu: '100m', memory: '256Mi' }, limits: { cpu: '1', memory: '768Mi' } },
          securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: { drop: ['ALL'] } },
          readinessProbe: { httpGet: { path: '/l3/health', port: 8080 }, periodSeconds: 5 },
          livenessProbe: { httpGet: { path: '/l3/health', port: 8080 }, periodSeconds: 15 },
          volumeMounts: [{ name: 'spool', mountPath: '/spool' }, { name: 'tmp', mountPath: '/tmp' }] }],
        volumes: [{ name: 'tmp', emptyDir: { sizeLimit: '64Mi' } }],
      } },
      volumeClaimTemplates: [{ metadata: { name: 'spool' }, spec: {
        accessModes: ['ReadWriteOnce'], storageClassName: zoneRedundant ? 'l3-spool-zrs' : 'managed-csi',
        resources: { requests: { storage: '2Gi' } } } }],
    } },
    { apiVersion: 'policy/v1', kind: 'PodDisruptionBudget', metadata: metadata('l3-audit'),
      spec: { minAvailable: 1, selector: { matchLabels: labels } } },
    policy('l3-proxy-ingress', labels, [{ namespaceSelector: {
      matchLabels: { 'kubernetes.io/metadata.name': 'llm-api-ingress' } } }], 8080),
    policy('l3-backend-ingress', gateway, [{ podSelector: { matchLabels: labels } }], 4000),
    egress('l3-egress', labels),
    ...ownerSyncDocuments,
  ];
}
if (process.argv[1]?.endsWith('/render.js')) {
  const [input, output] = process.argv.slice(2);
  if (!input || !output) throw new Error('Use render.js SETTINGS_JSON OUTPUT_JSON');
  const documents = render(JSON.parse(await readFile(input, 'utf8')) as DeploymentSettings);
  await writeFile(output, JSON.stringify({ apiVersion: 'v1', kind: 'List', items: documents }, null, 2),
    { mode: 0o600, flag: 'wx' });
}
