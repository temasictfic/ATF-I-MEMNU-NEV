import i18n from '../i18n'

export interface MuafReasons {
  userDisabled: string
  nonDoiUrl: string
  yearBefore: string
}

/** Build the localized Muaf exclusion reasons object using the supplied translator (or default i18n). */
export function getMuafReasons(
  translate: (key: string) => string = (key) => i18n.t(key),
): MuafReasons {
  return {
    userDisabled: translate('verification.excluded.userDisabled'),
    nonDoiUrl: translate('verification.excluded.nonDoiUrl'),
    yearBefore: translate('verification.excluded.yearBefore'),
  }
}
