import isEmpty from 'lodash-es/isEmpty';
import PropTypes from 'prop-types';
import React from 'react';
import { connect } from 'react-redux';

import Box from '@material-ui/core/Box';
import IconButton from '@material-ui/core/IconButton';
import Toolbar from '@material-ui/core/Toolbar';
import { makeStyles } from '@material-ui/core/styles';
import ImageBlurCircular from '@material-ui/icons/BlurCircular';
import ImageBlurOn from '@material-ui/icons/BlurOn';

import { TooltipWithContainerFromContext as Tooltip } from '~/containerContext';

import UAVOperationsButtonGroup from '~/components/uavs/UAVOperationsButtonGroup';

import MappingButtonGroup from './MappingButtonGroup';

import { isBroadcast } from '~/features/session/selectors';

const useStyles = makeStyles(
  {
    // Clips the separator of whichever section starts a row, see below.
    root: {
      flex: 1,
      minWidth: 0,
      overflow: 'hidden',
    },

    // The sections wrap onto further rows when the panel is too narrow. Each of
    // them carries its separator on its left edge; the negative margin moves the
    // separator of the first section of every row into the clipped area.
    sections: {
      marginLeft: -1,
    },

    // Floated so that it takes space from the first row only, leaving the whole
    // width of the panel to the rows below it.
    view: {
      alignItems: 'center',
      display: 'flex',
      float: 'right',
      height: 48,
    },
  },
  { name: 'UAVToolbar' }
);

/**
 * Main toolbar for controlling the UAVs.
 */
const UAVToolbar = React.forwardRef(
  ({ fitSelectedUAVs, isBroadcast, selectedUAVIds, ...rest }, ref) => {
    const classes = useStyles();
    const isSelectionEmpty = isEmpty(selectedUAVIds);

    return (
      <Toolbar ref={ref} disableGutters variant='dense' {...rest}>
        <Box className={classes.root}>
          <Box className={classes.sections}>
            {/* Comes first because a float only affects what follows it */}
            <Box className={classes.view}>
              {fitSelectedUAVs && (
                <Tooltip
                  content={
                    isSelectionEmpty
                      ? 'Fit all features into view'
                      : 'Fit selection into view'
                  }
                >
                  <IconButton
                    style={{ float: 'right' }}
                    onClick={fitSelectedUAVs}
                  >
                    {isSelectionEmpty ? <ImageBlurOn /> : <ImageBlurCircular />}
                  </IconButton>
                </Tooltip>
              )}

              <MappingButtonGroup />
            </Box>

            <UAVOperationsButtonGroup
              broadcast={isBroadcast}
              selectedUAVIds={selectedUAVIds}
            />
          </Box>
        </Box>
      </Toolbar>
    );
  }
);

UAVToolbar.propTypes = {
  fitSelectedUAVs: PropTypes.func,
  isBroadcast: PropTypes.bool,
  selectedUAVIds: PropTypes.array,
};

export default connect(
  // mapStateToProps
  (state) => ({
    isBroadcast: isBroadcast(state),
  }),
  // mapDispatchToProps
  {}
)(UAVToolbar);
