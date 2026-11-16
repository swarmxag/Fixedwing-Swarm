import { connect } from 'react-redux';

import {
  getDownloadProgressList,
  getDownloadRequestState,
  getGalleryState,
  getSavedImageBaseUrl,
  getSavedImages,
  getSelectedImages,
} from '~/features/Imagery/selector';
import {
  clearImageSelection,
  selectAllImages,
  toggleImageSelection,
} from '~/features/Imagery/slice';
import { isConnected } from '~/features/servers/selectors';
import { getSelectedUAVIds } from '~/features/uavs/selectors';
import { imageryClient } from '~/message-hub';

import CameraPanelView from './CameraPanelView';
import './style.css';

export const mapStateToProps = (state) => ({
  connected: isConnected(state),
  selectedUavIds: getSelectedUAVIds(state),
  downloadRequest: getDownloadRequestState(state),
  downloads: getDownloadProgressList(state),
  images: getSavedImages(state),
  selectedImages: getSelectedImages(state),
  imageBaseUrl: getSavedImageBaseUrl(state),
  gallery: getGalleryState(state),
});

export const mergeProps = (stateProps, { dispatch }) => ({
  ...stateProps,
  onDownload() {
    imageryClient.requestDownload(stateProps.selectedUavIds);
  },
  onRefresh() {
    imageryClient.refreshSavedImages();
  },
  onToggleImage(key) {
    dispatch(toggleImageSelection(key));
  },
  onToggleSelectAll() {
    const { images, selectedImages } = stateProps;
    dispatch(
      selectedImages.length === images.length
        ? clearImageSelection()
        : selectAllImages()
    );
  },
  onUseSelectedImages() {
    console.log('Using selected images:', stateProps.selectedImages);
  },
});

export default connect(mapStateToProps, null, mergeProps)(CameraPanelView);
