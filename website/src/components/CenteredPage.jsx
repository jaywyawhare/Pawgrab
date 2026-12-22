export default function CenteredPage({ children }) {
  return (
    <div style={{
      display: 'flex',
      flexDirection: 'column',
      alignItems: 'center',
      justifyContent: 'center',
      minHeight: 'calc(100vh - var(--navbar-height) - 100px)',
      padding: '2rem',
      textAlign: 'center',
      marginTop: 'var(--navbar-height)',
    }}>
      {children}
    </div>
  )
}
