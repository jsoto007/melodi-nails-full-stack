import { Suspense, lazy } from 'react';
import { Navigate, Route, Routes, useLocation } from 'react-router-dom';
import Header from './components/Header.jsx';
import Footer from './components/Footer.jsx';
import ScrollRestoration from './components/ScrollRestoration.jsx';
import RouteMeta from './components/RouteMeta.jsx';
import Landing from './pages/Landing.jsx';

// The landing page ships in the main bundle; every other page loads on demand.
const ActivateAccount = lazy(() => import('./pages/ActivateAccount.jsx'));
const AuthPage = lazy(() => import('./pages/AuthPage.jsx'));
const ForgotPassword = lazy(() => import('./pages/ForgotPassword.jsx'));
const ResetPassword = lazy(() => import('./pages/ResetPassword.jsx'));
const VerifyEmail = lazy(() => import('./pages/VerifyEmail.jsx'));
const AdminDashboard = lazy(() => import('./pages/AdminDashboard.jsx'));
const ClientPortalLayout = lazy(() => import('./pages/portal/ClientPortalLayout.jsx'));
const ClientDashboardPage = lazy(() => import('./pages/portal/ClientDashboardPage.jsx'));
const ClientAppointmentsPage = lazy(() => import('./pages/portal/ClientAppointmentsPage.jsx'));
const ClientProfilePage = lazy(() => import('./pages/portal/ClientProfilePage.jsx'));
const ShareYourIdea = lazy(() => import('./pages/ShareYourIdea.jsx'));
const BookingConfirmation = lazy(() => import('./pages/BookingConfirmation.jsx'));
const BlogLayout = lazy(() => import('./pages/blog/BlogLayout.jsx'));
const BlogIndex = lazy(() => import('./pages/blog/BlogIndex.jsx'));
const TattooAftercare = lazy(() => import('./pages/blog/TattooAftercare.jsx'));
const TattooFaq = lazy(() => import('./pages/blog/TattooFaq.jsx'));
const CustomFineLine = lazy(() => import('./pages/blog/CustomFineLine.jsx'));
const Policies = lazy(() => import('./pages/Policies.jsx'));

function PageLoading() {
  return (
    <div className="flex min-h-screen items-center justify-center bg-[#ECE7E2]" aria-busy="true">
      <span className="h-6 w-6 animate-spin rounded-full border-2 border-[#d9cbbc] border-t-[#2a3923]" />
    </div>
  );
}

export default function App() {
  const location = useLocation();
  const isPortalRoute = location.pathname.startsWith('/portal');

  return (
    <div className="min-h-screen bg-white text-gray-900 transition-colors duration-300">
      <div id="top" className="sr-only" tabIndex="-1" aria-label="Top of page">
        Top
      </div>
      {!isPortalRoute && <Header />}
      <ScrollRestoration />
      <RouteMeta />
      <Suspense fallback={<PageLoading />}>
        <Routes>
          <Route path="/portal/*" element={<ClientPortalLayout />}>
            <Route index element={<Navigate to="dashboard" replace />} />
            <Route path="dashboard" element={<ClientDashboardPage />} />
            <Route path="appointments" element={<ClientAppointmentsPage />} />
            <Route path="profile" element={<ClientProfilePage />} />
            <Route path="*" element={<Navigate to="dashboard" replace />} />
          </Route>
          <Route path="/" element={<Landing />} />
          <Route path="/auth" element={<AuthPage />} />
          <Route path="/forgot-password" element={<ForgotPassword />} />
          <Route path="/reset-password" element={<ResetPassword />} />
          <Route path="/verify-email" element={<VerifyEmail />} />
          <Route path="/activate-account" element={<ActivateAccount />} />
          <Route path="/appointments/new" element={<ShareYourIdea />} />
          <Route path="/booking/confirmation" element={<BookingConfirmation />} />
          <Route path="/policies" element={<Navigate to="/policies/terms" replace />} />
          <Route path="/policies/terms" element={<Policies />} />
          <Route path="/blog" element={<BlogLayout />}>
            <Route index element={<BlogIndex />} />
            <Route path="aftercare" element={<TattooAftercare />} />
            <Route path="faq" element={<TattooFaq />} />
            <Route path="custom-fine-line" element={<CustomFineLine />} />
          </Route>
          <Route path="/dashboard/user" element={<Navigate to="/portal/dashboard" replace />} />
          <Route path="/dashboard/admin/*" element={<AdminDashboard />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Suspense>
      {!isPortalRoute && <Footer />}
    </div>
  );
}
