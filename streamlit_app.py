"""Authenticated read-only remote view of actual Simulink telemetry."""
import hmac
import time
import pandas as pd
import streamlit as st
from iot_gateway import Firebase

PROJECT_TITLE = 'IOT BASED THREE PHASE MOTOR PROTECTION AND MONITORING SYSTEM'
STUDENTS = (
    ('STEPHEN ATTUAH', 'STUBTECH232817'),
    ('AWUAKYE BISMAR', 'STUBTECH 232819'),
    ('Mantey Collins', r'STUBTECH 232848 L\Cpl'),
    ('Shaibu Muniru', 'STUBTECH232791'),
)

st.set_page_config(page_title=PROJECT_TITLE,page_icon=':material/electric_bolt:',layout='wide')
st.title(f':blue[{PROJECT_TITLE}]',text_alignment='center')
st.caption('PROJECT STUDENTS',text_alignment='center')
for column, (name, registration) in zip(st.columns(4,border=True), STUDENTS):
    with column:
        st.markdown(f'**{name}**',text_alignment='center')
        st.caption(registration,text_alignment='center')
st.caption('4 kW induction motor · Direct-On-Line · Actual Simulink measurements',text_alignment='center')
required=['DASHBOARD_PASSWORD','FIREBASE_DATABASE_URL','FIREBASE_API_KEY','FIREBASE_EMAIL','FIREBASE_PASSWORD']
try:
    config={k:str(st.secrets[k]) for k in required}
except (KeyError,FileNotFoundError):
    st.info('Configure the dashboard secrets using the operating guide. No model data has been loaded.')
    st.stop()
if not st.session_state.get('authenticated'):
    _,access,_=st.columns([1,2,1])
    with access:
        with st.container(border=True):
            st.subheader('Dashboard access',icon=':material/lock:')
            supplied=st.text_input('Dashboard password',type='password')
            if st.button('Sign in',type='primary',width='stretch'):
                if hmac.compare_digest(supplied,config['DASHBOARD_PASSWORD']):
                    st.session_state.authenticated=True
                    st.rerun()
                else:
                    st.error('Password not accepted.')
    st.stop()
if 'firebase' not in st.session_state:
    st.session_state.firebase=Firebase(config)

@st.fragment(run_every='3s')
def live_view():
    try:
        data=st.session_state.firebase.request('GET','latest')
    except Exception:
        st.error('Firebase is unavailable or authentication failed. Local motor protection continues independently.')
        return
    if not data:
        st.info('Waiting for the first uploaded measurement.')
        return
    age=max(0,time.time()-data['acquired_epoch'])
    if age>15:
        st.warning(f'Stale telemetry · {age:.0f} seconds since acquisition. Values below are retained measurements.')
    else:
        st.success(f'Live measurements · acquired {age:.1f} seconds ago')
    col1,col2,col3=st.columns(3)
    col1.metric('Rotor speed',f"{data['rpm']:,.0f} rpm",border=True,icon=':material/speed:')
    col2.metric('Estimated winding temperature',f"{data['temperature_c']:.1f} °C",border=True,icon=':material/thermostat:')
    col3.metric('Voltage imbalance',f"{data['vuf_pct']:.2f}%",border=True,icon=':material/equalizer:')
    left,right=st.columns([2,1])
    with left:
        with st.container(border=True):
            st.subheader('Electrical measurements',icon=':material/electric_bolt:')
            st.dataframe(pd.DataFrame({'Phase':['A','B','C'],'Voltage RMS (V)':data['phase_v'],
                'Feeder current RMS (A)':data['current_a']}),hide_index=True,width='stretch',
                column_config={
                    'Voltage RMS (V)':st.column_config.NumberColumn(format='%.1f'),
                    'Feeder current RMS (A)':st.column_config.NumberColumn(format='%.2f'),
                })
    with right:
        with st.container(border=True):
            st.subheader('Motor status',icon=':material/settings:')
            state_color='red' if data['fault_code'] else ('green' if data['state']=='Running' else 'blue')
            st.badge(data['state'],color=state_color)
            if data['fault_code']: st.error(data['fault'])
            else: st.caption('No latched protective fault')
            for label,closed in [('Breaker',data['breaker_command']),('Contactor',data['contactor_command'])]:
                color='green' if closed else 'gray'
                state='CLOSED' if closed else 'OPEN'
                st.markdown(f'**{label} command:** :{color}-badge[{state}]')
            st.progress(min(1.0,max(0.0,float(data['exposure']))),
                text=f"Overload exposure: {data['exposure']:.3f} / 1")
    st.caption(f"Acquired UTC: {data['acquired_utc']} · Simulation time: {data['simulation_s']:.3f} s. These clocks have different meanings.")
    with st.container(border=True):
        st.subheader('Recorded trip history',icon=':material/history:')
        try:
            events=st.session_state.firebase.request('GET','events') or {}
            rows=[{'Recorded UTC':e['acquired_utc'],'Fault':e['fault'],'Initiation (s)':e['initiation_s'],
                   'Detection (s)':e['detection_s'],'Trip (s)':e['trip_s'],'Isolation (s)':e['isolation_s'],
                   'Event ID':key} for key,e in events.items()]
            if rows: st.dataframe(pd.DataFrame(rows).sort_values('Recorded UTC',ascending=False),hide_index=True,width='stretch')
            else: st.caption('No uploaded trip events.')
        except Exception:
            st.warning('Fault history could not be retrieved.')
    with st.expander('Communication status',icon=':material/cloud:'):
        status=data.get('gateway_status',{})
        cloud,alerts=st.columns(2)
        cloud.markdown('**Firebase**')
        cloud.caption(str(status.get('firebase','Waiting for status')))
        alerts.markdown('**Telegram**')
        alerts.caption(str(status.get('telegram','Not configured')))
        st.caption('Telegram “API accepted” confirms the API response. Confirm receipt on the authorized phone separately. Remote Stop is available only through the authorized Telegram account.')

live_view()
