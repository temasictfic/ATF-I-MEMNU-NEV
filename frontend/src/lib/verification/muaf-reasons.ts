import type { TFunction } from 'i18next'
import i18n from '../i18n'
import type { ExcludableCategory, ExclusionReasons } from './exclusion'

export type MuafReasons = ExclusionReasons

/** Build the localized Muaf exclusion reasons object using the supplied translator (or default i18n). */
export function getMuafReasons(
  translate: TFunction | ((key: string) => string) = i18n.t.bind(i18n),
): MuafReasons {
  const tr = (key: string, opts?: Record<string, string | number>): string => {
    if (opts) {
      return String((translate as TFunction)(key, opts))
    }
    return String(translate(key))
  }
  const categories: Record<ExcludableCategory, string> = {
    proceedings_article: tr('verification.excluded.categories.proceedings_article'),
    book: tr('verification.excluded.categories.book'),
    dataset: tr('verification.excluded.categories.dataset'),
    thesis: tr('verification.excluded.categories.thesis'),
    patent: tr('verification.excluded.categories.patent'),
    preprint: tr('verification.excluded.categories.preprint'),
    report_other: tr('verification.excluded.categories.report_other'),
  }
  return {
    userDisabled: tr('verification.excluded.userDisabled'),
    nonDoiUrl: tr('verification.excluded.nonDoiUrl'),
    yearBefore: tr('verification.excluded.yearBefore'),
    yearBeforeWithYear: (year: number) =>
      tr('verification.excluded.yearBeforeDynamic', { year, prevYear: year - 1 }),
    categories,
  }
}
