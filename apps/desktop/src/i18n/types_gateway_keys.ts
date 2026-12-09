/** Settings › Keys (openspec keys-settings 4.1): the gateway's credential slots. Wording follows
 *  the phone page (hermes-material `keys_*` strings); only the Touch ID lines are Mac-specific. */
export interface GatewayKeysTranslations {
  title: string
  intro: string
  groupAttention: string
  groupPlugins: string
  groupProviders: string
  working: string
  endsIn: (last4: string) => string
  signedIn: string
  setUntested: string
  setInDotenv: string
  noKey: string
  needsSignIn: string
  rejected: string
  rejectedCode: (code: string) => string
  signInFailed: string
  statusUnknown: string
  fix: string
  add: string
  signIn: string
  storedIn1Password: string
  empty: string
  loadFailed: string
  unsupported: string
  back: string
  ownerMcp: string
  ownerPlugin: string
  ownerProvider: string
  sectionKey: string
  hiddenForGood: string
  maskedUnknown: string
  inOnePassword: string
  dotenvDetail: string
  replace: string
  addKey: string
  testNow: string
  testing: string
  remove: string
  removeTitle: (name: string) => string
  removeBody: (owner: string) => string
  removeConfirm: string
  actionFailed: string
  lastUsed: (when: string) => string
  lastCheckedAt: (time: string) => string
  sheetReplaceTitle: (name: string) => string
  sheetAddTitle: (name: string) => string
  sheetBody: (owner: string) => string
  sheetFieldLabel: string
  sheetFieldHint: string
  sheetPaste: string
  sheetNothingPasted: string
  sheetPastedEndsIn: (last4: string) => string
  confirmTitle: string
  confirmBody: string
  confirmTouch: string
  /** macOS shows this as "“Hermes” is trying to <reason>." */
  confirmReason: string
  confirmUnavailable: string
  sheetSaving: (owner: string) => string
  sheetSaved: string
  sheetAccepted: (owner: string, last4: string) => string
  sheetUntested: (owner: string, last4: string) => string
  sheetRevokeOld: (owner: string) => string
  sheetRejectedTitle: (owner: string) => string
  sheetRejectedRestore: (last4: string) => string
  sheetRejectedBody: (last4: string) => string
  sheetRestore: string
  sheetTryAnother: string
  sheetRestoring: string
  sheetRestored: string
  sheetRestoredBody: (last4: string) => string
  done: string
  cancel: string
  save: string
  errorNonce: string
  errorWriteFailed: string
  errorNotHermes: string
  errorNothingToRestore: string
  errorUnsupported: string
  signInUnavailable: string
  signInStarted: string
  signInInBrowser: string
  move: string
  moveDetail: (owner: string) => string
  moving: string
  moved: string
  moveUndone: string
  moveUndoneBody: (owner: string) => string
}
