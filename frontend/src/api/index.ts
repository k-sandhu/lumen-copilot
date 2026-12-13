/**
 * Public surface of the api/ boundary. Import from here, not from deep paths.
 * This is the ONLY module the rest of the app uses to reach the backend.
 */
export { ApiError, request, requestV2, registerRefreshHandler } from './client';
export type { RequestOptions } from './client';
export { getHealth, getReadiness } from './health';
export { login, refresh, getCurrentUser, logout, installAuthRefresh } from './auth';
export {
  listCollections,
  createCollection,
  updateCollection,
  deleteCollection,
  listDocuments,
  getDocument,
  deleteDocument,
  uploadDocument,
  fetchDocumentContent,
  createDocumentAccessUrl,
  fetchDocumentTranscript,
  fetchDocumentText,
} from './documents';
export type { PageQuery, UploadDocumentArgs, DocumentContent } from './documents';
export {
  initiateDocumentUpload,
  getDocumentUpload,
  signDocumentUploadParts,
  completeDocumentUpload,
  abortDocumentUpload,
  putSignedUploadPart,
  DirectUploadManager,
  DirectUploadError,
  StorageUploadError,
  documentUploadManager,
} from './documentUploads';
export type {
  DirectUploadInput,
  DirectUploadPhase,
  DirectUploadProgress,
  DirectUploadTransport,
  DirectUploadManagerOptions,
  UploadedPartEtag,
} from './documentUploads';
export {
  listChatSessions,
  searchChatMessages,
  createChatSession,
  getChatSession,
  updateChatSession,
  deleteChatSession,
  getSandboxSession,
  resetSandboxSession,
  closeSandboxSession,
  listMessages,
  sendMessage,
  cancelChatStream,
  getSessionUsage,
} from './chat';
export type { PageParams } from './chat';
export { listModels } from './models';
export { listTools } from './tools';
export { search } from './search';
export { getPreferences, updatePreferences } from './preferences';
export { updateAvatar, clearAvatar } from './user';
export {
  listSavedSearches,
  createSavedSearch,
  getSavedSearch,
  updateSavedSearch,
  deleteSavedSearch,
} from './savedSearches';
export { suggestSearch, listRecentSearches, clearRecentSearches } from './suggest';
export { listAuditEvents } from './audit';
export {
  listMembers,
  attestMemberIdentity,
  listGroups,
  createGroup,
  getGroup,
  renameGroup,
  deleteGroup,
  listGroupMembers,
  addGroupMember,
  removeGroupMember,
  getModelGovernance,
  getRiskTiers,
  getToolPolicy,
  updateToolPolicy,
  getSandboxPolicy,
  updateSandboxPolicy,
  listLlmProviders,
  createLlmProvider,
  updateLlmProvider,
  deleteLlmProvider,
  refreshLlmProvider,
  testLlmProviderConnection,
  updateTenantBranding,
  clearTenantBranding,
  getAutonomyPolicy,
  updateAutonomyPolicy,
  listGovernedAssistants,
  certifyAssistant,
  featureAssistant,
  disableAssistant,
  transferAssistantOwnership,
  disableOrphanedAssistants,
} from './admin';
export type { BulkOrphanResult } from './admin';
export {
  listIdentityProviders,
  createIdentityProvider,
  updateIdentityProvider,
  deleteIdentityProvider,
  testIdentityProvider,
  listTenantDomains,
  addTenantDomain,
  verifyTenantDomain,
  deleteTenantDomain,
  getTenantAuthPolicy,
  updateTenantAuthPolicy,
  setMemberBreakGlass,
  listScimTokens,
  createScimToken,
  getScimToken,
  revokeScimToken,
} from './identity';
// Note: sources.ts also exports a `PageQuery` identical to documents.ts's; the
// public one is already re-exported above, so we expose only the functions here.
export { listSources, createSource, connectSource, syncSource, deleteSource } from './sources';
export {
  listAssistants,
  createAssistant,
  draftAssistant,
  getAssistant,
  updateAssistant,
  deleteAssistant,
  publishAssistant,
  listAssistantVersions,
  rollbackAssistant,
  testAssistant,
} from './assistants';
export type { AssistantPageQuery, AssistantVersionPageQuery } from './assistants';
export {
  listSchedules,
  createSchedule,
  getSchedule,
  updateSchedule,
  deleteSchedule,
  pauseSchedule,
  resumeSchedule,
  runScheduleNow,
} from './schedules';
export type { SchedulePageQuery } from './schedules';
export { listRuns, getRun, resumeRun, cancelRun, rerouteRun } from './runs';
export type { RunPageQuery } from './runs';
export { listRunDeliveries, markRunDeliveryRead } from './runDeliveries';
export type { RunDeliveryPageQuery } from './runDeliveries';
export { getCodeRun, cancelCodeRun } from './codeRuns';
export { listArtifacts, getArtifact, deleteArtifact, fetchArtifactContent } from './artifacts';
export type { ArtifactContent } from './artifacts';
export {
  listMcpServers,
  registerMcpServer,
  getMcpServer,
  updateMcpServer,
  deleteMcpServer,
  testMcpServer,
  listMcpServerTools,
} from './mcpServers';
export type { McpPageQuery } from './mcpServers';
export {
  getAccessToken,
  hasAccessToken,
  setAccessToken,
  clearAccessToken,
  subscribeToken,
} from './token';
export { WsClient, parseEnvelope, resolveWsUrl } from './ws';
export type { TokenChangeReason } from './token';
export type { WsClientOptions, WsConnectionState } from './ws';
export {
  UI_BLOCK_SCHEMA_VERSION,
  MAX_UI_BLOCKS_PER_MESSAGE,
  MAX_UI_BLOCK_PAYLOAD_BYTES,
  MAX_TABLE_COLUMNS,
  MAX_TABLE_ROWS,
  MAX_CHART_SERIES,
  MAX_CHART_DATA_POINTS,
  MAX_KPI_CARDS,
  MAX_ACTIONS_PER_BLOCK,
  MAX_CITATION_REFS,
  MAX_EVIDENCE_HANDLES,
  MAX_CELL_STRING_LENGTH,
  UiBlockValidationError,
  parseUiBlock,
  isUiBlock,
  parseChatUiBlockEventData,
  isChatUiBlockEventData,
  parseUiBlockEnvelope,
  uiBlockFromWsEvent,
  dedupeUiBlocks,
} from './uiBlocks';
export type {
  UiBlock,
  TableUiBlock,
  ChartUiBlock,
  KpiGridUiBlock,
  RedactedUiBlock,
  UiBlockProvenance,
  UiBlockKind,
  UiBlockStatus,
  UiBlockRedactedReason,
  UiBlockRiskTier,
  UiBlockCitationKind,
  UiBlockActionKind,
  TableColumnDataType,
  TableSortDirection,
  ChartType,
  ChartAxisType,
  ChartColorToken,
  KpiDeltaDirection,
  KpiDeltaSentiment,
  UiBlockCellValue,
  UiBlockDatasetRef,
  UiBlockArtifactRef,
  UiBlockCitationRef,
  UiBlockActionTargetRef,
  UiBlockAction,
  UiBlockTableColumn,
  UiBlockTableRow,
  UiBlockTablePagination,
  UiBlockTableSort,
  UiBlockChartAxis,
  UiBlockChartSeries,
  UiBlockChartAccessibleTable,
  UiBlockKpiDelta,
  UiBlockKpiCard,
  ChatUiBlockEventData,
  ChatTableUiBlock,
  ChatChartUiBlock,
  ChatKpiGridUiBlock,
  ChatRedactedUiBlock,
  WsUiBlockDatasetRef,
  WsUiBlockArtifactRef,
  WsUiBlockCitationRef,
  WsUiBlockActionTargetRef,
  WsUiBlockAction,
  WsUiBlockTableColumn,
  WsUiBlockTableRow,
  WsUiBlockTablePagination,
  WsUiBlockTableSort,
  WsUiBlockChartAxis,
  WsUiBlockChartSeries,
  WsUiBlockChartAccessibleTable,
  WsUiBlockKpiDelta,
  WsUiBlockKpiCard,
} from './uiBlocks';
export {
  API_BASE_URL,
  WS_BASE_URL,
  DEV_PAGES_ENABLED,
  getApiBaseUrl,
  getWsBaseUrl,
  getHealthBaseUrl,
  parseBoolFlag,
} from './env';
export { AUDIT_EVENT_TYPES } from './types';
export type * from './types';
export {
  listTaskLists,
  createTaskList,
  getTaskList,
  inviteTaskMember,
  removeTaskMember,
  listWorkTasks,
  createWorkTask,
  getWorkTask,
  updateWorkTask,
} from './workTasks';

export {
  cancelDatabaseQuery,
  executeGovernedSql,
  openGovernedCell,
  planGovernedSql,
  changeDatabaseControl,
  listDatabaseControls,
  listDatabaseSources,
  planDatabaseQuery,
  runDatabaseQuery,
} from './database';
export type {
  DatabaseCatalog,
  ChatSqlCell,
  ChatSqlResult,
  DatabaseControl,
  DatabaseControlChange,
  DatabaseControls,
  DatabaseDraft,
  DatabasePage,
  DatabaseParameters,
  DatabaseQuery,
  DatabaseQuestion,
  DatabaseSource,
  DatabaseView,
} from './database';
