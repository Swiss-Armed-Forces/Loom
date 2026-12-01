import { useTranslation } from "react-i18next";

import { useAppSelector } from "@app/hooks";
import {
    selectHasMoreResults,
    selectLoadedFiles,
    selectTotalFiles,
} from "@app/slices/searchSlice";

import styles from "./SearchResultCountText.module.css";

/**
 * How much of the result set is in hand, at the end of the list.
 *
 * This is where paging actually happens, so "how much is left below me" is
 * worth saying here even though the tab above reports the whole set. With
 * nothing left to load there is no progress left to report and it collapses
 * to the count alone, rather than claiming to show 106 of 106.
 *
 * Whether anything is left is paging's answer, not a comparison of the two
 * counts: paging can end with the loaded count below the total — a page whose
 * ids the list already holds ends it — and a progress figure that can never
 * reach its total would sit there forever. What the settled line then counts
 * is the list it sits under, which is the loaded count; the tab above keeps
 * reporting the backend's count of the query, and the bulk actions sweep that
 * larger set.
 */
export const SearchResultCountText = () => {
    const totalFiles = useAppSelector(selectTotalFiles);
    const loadedFiles = useAppSelector(selectLoadedFiles);
    const hasMore = useAppSelector(selectHasMoreResults);

    const { t } = useTranslation();
    const complete = !hasMore;

    return (
        <div className={styles.resultCount}>
            {complete
                ? t("generalSearchView.resultCountsComplete", {
                      totalCount: loadedFiles,
                  })
                : t("generalSearchView.resultCounts", {
                      actualCount: loadedFiles,
                      totalCount: totalFiles,
                  })}
        </div>
    );
};
