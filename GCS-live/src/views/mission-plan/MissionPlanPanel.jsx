/**
 * @file Plan Mission panel: Auto mission (written to the flight
 * controllers, AutoPlanEditor) or Guided mission (swarm commands played one
 * after another by the plan runner, GuidedPlanEditor).
 */

import React, { useEffect } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import { Box, Tab, Tabs, Typography } from '@material-ui/core';

import { setAddOnMap, setMissionType } from '~/features/mission-plan/slice';

import AutoPlanEditor from './AutoPlanEditor';
import GuidedPlanEditor from './GuidedPlanEditor';

const HINTS = {
  auto: 'Mission stored on each flight controller. Written, terrain-checked and read back — nothing is started from here.',
  guided: 'Swarm commands played one after another by the plan runner on the swarm computer.',
};

const tabStyle = { minHeight: 36, padding: '4px 12px' };

const MissionPlanPanel = () => {
  const dispatch = useDispatch();
  const missionType = useSelector((state) => state.missionPlan.missionType);

  // With the panel closed, map clicks must not keep adding plan items
  useEffect(() => () => dispatch(setAddOnMap(false)), [dispatch]);

  return (
    <Box style={{ padding: '4px 8px 8px', fontSize: 12 }}>
      <Tabs
        value={missionType}
        indicatorColor='primary'
        textColor='primary'
        variant='fullWidth'
        style={{ minHeight: 36 }}
        onChange={(_event, value) => dispatch(setMissionType(value))}
      >
        <Tab value='auto' label='Auto mission' style={tabStyle} />
        <Tab value='guided' label='Guided mission' style={tabStyle} />
      </Tabs>
      <Typography variant='caption' component='div' style={{ opacity: 0.7, margin: '4px 0' }}>
        {HINTS[missionType]}
      </Typography>
      {missionType === 'guided' ? <GuidedPlanEditor /> : <AutoPlanEditor />}
    </Box>
  );
};

export default MissionPlanPanel;
