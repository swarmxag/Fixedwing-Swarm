/**
 * @file Small pieces shared by the Auto and Guided editors of the Plan
 * Mission panel: table styles, the number input, the "Click map to add"
 * switch, toolbars and text-file save / load.
 */

import PropTypes from 'prop-types';
import React from 'react';
import { useDispatch, useSelector } from 'react-redux';
import { Box, Button, FormControlLabel, Switch, TextField, Tooltip, Typography } from '@material-ui/core';
import ArrowDownward from '@material-ui/icons/ArrowDownward';
import ArrowUpward from '@material-ui/icons/ArrowUpward';
import DeleteOutline from '@material-ui/icons/DeleteOutline';

import { setSelectedTool } from '~/features/map/tools';
import { setAddOnMap } from '~/features/mission-plan/slice';
import { Tool } from '~/views/map/tools';

export const cell = { padding: '2px 4px', whiteSpace: 'nowrap', verticalAlign: 'middle' };
export const numberCell = { ...cell, textAlign: 'right', opacity: 0.85 };
export const headCell = {
  ...cell,
  fontWeight: 600,
  opacity: 0.75,
  borderBottom: '1px solid rgba(128, 128, 128, 0.35)',
};
export const muted = { opacity: 0.6, fontSize: 11 };
export const tableStyle = { borderCollapse: 'collapse', fontSize: 12, width: '100%' };

export const rowBackground = ({ running, selected }) =>
  running ? 'rgba(50, 205, 50, 0.18)' : selected ? 'rgba(255, 165, 0, 0.16)' : undefined;

const inputStyle = (width) => ({ style: { width, fontSize: 12, padding: '2px 0' } });

/**
 * Number field. A cleared field gives `emptyValue` (null by default, so a
 * height nobody entered is never sent as 0).
 */
export const NumberInput = ({ value, onChange, width = 56, disabled = false, emptyValue = null, title }) => (
  <TextField
    type='number'
    title={title}
    value={disabled || value === null || value === undefined ? '' : value}
    disabled={disabled}
    inputProps={inputStyle(width)}
    onClick={(e) => e.stopPropagation()}
    onChange={(e) => {
      const v = Number.parseFloat(e.target.value);
      onChange(e.target.value === '' || !Number.isFinite(v) ? emptyValue : v);
    }}
  />
);

NumberInput.propTypes = {
  value: PropTypes.number,
  onChange: PropTypes.func.isRequired,
  width: PropTypes.number,
  disabled: PropTypes.bool,
  emptyValue: PropTypes.number,
  title: PropTypes.string,
};

/** A row of controls with even spacing; `right` is pushed to the far end. */
export const Toolbar = ({ children, right, style }) => (
  <Box display='flex' alignItems='center' flexWrap='wrap' style={{ gap: 8, ...style }}>
    {children}
    {right && <Box style={{ marginLeft: 'auto' }}>{right}</Box>}
  </Box>
);

Toolbar.propTypes = {
  children: PropTypes.node,
  right: PropTypes.node,
  style: PropTypes.object,
};

export const SectionTitle = ({ children }) => (
  <Typography variant='overline' style={{ display: 'block', lineHeight: 1.6, marginTop: 8, opacity: 0.7 }}>
    {children}
  </Typography>
);

SectionTitle.propTypes = { children: PropTypes.node };

/**
 * Small outlined button with a tooltip. The tooltip sits on a wrapper, so it
 * still explains a disabled button (a disabled button gets no mouse events).
 */
export const ActionButton = ({ tip, children, style, ...rest }) => {
  const button = (
    <Button size='small' variant='outlined' style={{ textTransform: 'none', ...style }} {...rest}>
      {children}
    </Button>
  );
  return tip ? (
    <Tooltip arrow title={tip} enterDelay={400}>
      <span style={{ display: 'inline-flex' }}>{button}</span>
    </Tooltip>
  ) : (
    button
  );
};

ActionButton.propTypes = {
  tip: PropTypes.node,
  children: PropTypes.node,
  style: PropTypes.object,
};

/** Thin vertical line between groups of buttons in a toolbar. */
export const ToolbarDivider = () => (
  <Box style={{ width: 1, alignSelf: 'stretch', background: 'rgba(128, 128, 128, 0.35)', margin: '0 4px' }} />
);

/** Map clicks add items to the plan shown in the panel while this is on. */
export const ClickMapSwitch = ({ disabled = false }) => {
  const dispatch = useDispatch();
  const checked = useSelector((state) => state.missionPlan.addOnMap);
  return (
    <FormControlLabel
      style={{ marginRight: 4 }}
      control={
        <Switch
          size='small'
          color='primary'
          checked={checked}
          disabled={disabled}
          onChange={(e) => {
            // Plan clicks and the map's own drawing tools never share a click
            if (e.target.checked) {
              dispatch(setSelectedTool(Tool.SELECT));
            }

            dispatch(setAddOnMap(e.target.checked));
          }}
        />
      }
      label={<span style={{ fontSize: 13 }}>Click map to add</span>}
    />
  );
};

ClickMapSwitch.propTypes = { disabled: PropTypes.bool };

/** Move / delete buttons acting on the selected row (index null = none). */
export const RowActions = ({ index, count, onMove, onDelete }) => {
  const none = index === null || index === undefined || index >= count;
  const square = { minWidth: 0, padding: '3px 6px' };
  const hint = none ? ' (select a row first)' : '';
  return (
    <>
      <ActionButton tip={`Move the selected row up${hint}`} style={square} disabled={none || index === 0} onClick={() => onMove(-1)}>
        <ArrowUpward fontSize='small' />
      </ActionButton>
      <ActionButton tip={`Move the selected row down${hint}`} style={square} disabled={none || index === count - 1} onClick={() => onMove(1)}>
        <ArrowDownward fontSize='small' />
      </ActionButton>
      <ActionButton tip={`Delete the selected row${hint}`} disabled={none} startIcon={<DeleteOutline fontSize='small' />} onClick={onDelete}>
        Delete row
      </ActionButton>
    </>
  );
};

RowActions.propTypes = {
  index: PropTypes.number,
  count: PropTypes.number.isRequired,
  onMove: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
};

/** Offer `text` as a download named `name`. */
export const saveTextFile = (text, name, type = 'text/plain') => {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([text], { type }));
  a.download = name;
  a.click();
  URL.revokeObjectURL(a.href);
};

/** The chosen file of an <input type=file> change event, as text (or null). */
export const readChosenFile = async (event) => {
  const file = event.target.files?.[0];
  event.target.value = ''; // the same file can be chosen again
  return file ? { name: file.name, text: await file.text() } : null;
};
