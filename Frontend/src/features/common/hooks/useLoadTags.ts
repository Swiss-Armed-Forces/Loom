import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "react-toastify";

import { loadTags } from "@app/api";
import { useAppDispatch } from "@app/hooks";
import { setTags } from "@app/slices/searchSlice";

/**
 * Refreshes the tag vocabulary in the store when the component mounts.
 *
 * The tag pickers offer whatever `search.tags` holds, so a dialog opened long after
 * the last search would otherwise offer a stale list.
 */
export const useLoadTags = (): void => {
    const dispatch = useAppDispatch();
    const { t } = useTranslation();

    useEffect(() => {
        loadTags()
            .then((tags) => dispatch(setTags(tags)))
            .catch((error) =>
                toast.error(t("tags.loadErrorToast", { err: error })),
            );
    }, [dispatch, t]);
};
